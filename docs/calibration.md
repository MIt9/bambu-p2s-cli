# BambuStudio Calibration Architecture & CLI Reproducibility Research

## 1. Executive Summary

This document presents a comprehensive technical investigation into the calibration systems bundled with BambuStudio (`resources/calib/`), analyzing how the GUI prepares each calibration test, how parameter variation is achieved during slicing and G-code generation, and whether the BambuStudio Command Line Interface (CLI) can reproduce genuinely correct calibration jobs.

### Findings Matrix

| Test Name | Bundled Resource File(s) | GUI Preparation Mechanism | Slicer / GCode Variation Mechanism | Supported by CLI? | Reason |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **Filament Flow (Pass 1)** | `filament_flow/flowrate-test-pass1.3mf` | `Plater::calib_flowrate` (`Plater.cpp:21210`), `CalibUtils::calib_flowrate` (`CalibUtils.cpp:800`) | Per-object `print_flow_ratio` dynamically assigned from object name suffix; Z scaled; `CalibMode::Calib_Flow_Rate` set | **NO** | Modifiers are **not** baked into 3MF. CLI lacks per-object config assignment and `CalibMode` support; produces uniform flow on all patches. |
| **Filament Flow (Pass 2)** | `filament_flow/flowrate-test-pass2.3mf` | `Plater::calib_flowrate` (`Plater.cpp:21210`), `CalibUtils::calib_flowrate` (`CalibUtils.cpp:800`) | Same as Pass 1: per-object `print_flow_ratio` assigned in C++ memory from object name suffix | **NO** | Same as Pass 1. Slicing 3MF via CLI prints all patches with default uniform flow ratio. |
| **Pressure Advance (Pattern)** | `pressure_advance/pa_pattern.3mf` | `Plater::_calib_pa_pattern` (`Plater.cpp:21100`), `CalibUtils::calib_pa_pattern` (`CalibUtils.cpp:945`) | `CalibPressureAdvancePattern` (`Calib.cpp:498`) dynamically synthesizes custom G-code in memory | **NO** | CLI cannot invoke in-memory G-code generator or adjust pattern geometry/offsets; bundled 3MF only contains a static unadapted template. |
| **Pressure Advance (Tower)** | `pressure_advance/tower.stl`, `tower_with_seam.stl` | `Plater::_calib_pa_tower` (`Plater.cpp:21147`) | Dynamic mesh `cut()` to range height; `CalibMode::Calib_PA_Tower` modulates `M900 K` per layer in `GCode.cpp:4747` | **NO** | CLI cannot cut STL mesh or pass `Calib_Params` (`mode`, `start`, `step`); slicing produces a constant PA tower. |
| **Pressure Advance (Line)** | `pressure_advance/pressure_advance_test.stl` | `GCode.cpp:3121-3140`, `Calib.cpp:407` (`CalibPressureAdvanceLine`) | `CalibPressureAdvanceLine::generate_test` intercepts toolpaths and generates custom G-code | **NO** | CLI cannot set `CalibMode::Calib_PA_Line`; slicing generates static unmodulated toolpaths. |
| **Pressure Advance (Auto Line)** | `pressure_advance/auto_pa_line_single.3mf`, `auto_pa_line_dual.3mf` | `CalibUtils::calib_auto_pa_line` (`CalibUtils.cpp:1151`) | Dynamic extruder/nozzle binding, LiDAR scan routines, printer calibration commands | **NO** | Requires GUI LiDAR calibration flow and active printer calibration commands (violating MCP safety boundaries). |
| **Temperature Tower** | `temperature_tower/temperature_tower.stl` | `Plater::calib_temp` (`Plater.cpp:21320`) | Top & bottom mesh `cut()` to range; `CalibMode::Calib_Temp_Tower` modulates temperature per 10mm in `GCode.cpp:4750` | **NO** | CLI cannot cut mesh or inject temperature steps per height; slices at single uniform preset temperature. |
| **Retraction Tower** | `retraction/retraction_tower.stl` | `Plater::calib_retraction` (`Plater.cpp:21488`) | Mesh `cut()` to range; `CalibMode::Calib_Retraction_tower` updates `retraction_length` per layer in `GCode.cpp:4762` | **NO** | CLI cannot cut mesh or modulate retraction length per layer; slices at single constant retraction length. |
| **VFA (Vertical Fine Artifacts)** | `vfa/VFA.stl` | `Plater::calib_VFA` (`Plater.cpp:21547`) | Mesh `cut()` to range; `CalibMode::Calib_VFA_Tower` modulates `outer_wall_speed` per 5mm in `GCode.cpp:4758` | **NO** | CLI cannot cut mesh or modulate speed per height; slices at constant preset wall speed. |
| **Volumetric Speed** | `volumetric_speed/SpeedTestStructure.step` | `Plater::calib_max_vol_speed` (`Plater.cpp:21385`) | Mesh `scale()` and `cut()`; `CalibMode::Calib_Vol_speed_Tower` ramps `outer_wall_speed` per layer in `GCode.cpp:4754` | **NO** | CLI cannot cut mesh or ramp speed per layer; slices at constant speed. |

**Conclusion:** **None (0 out of 8)** of the bundled calibration tests can be correctly reproduced using the BambuStudio CLI. As mandated by the specification, the `prepare_calibration` tool **is not added** to avoid faking calibration prints that lack the intended parameter variations.

---

## 2. BambuStudio Calibration Architecture

### 2.1 Calibration Modes and Parameters

BambuStudio models calibration state through C++ data structures defined in `src/libslic3r/Calib.hpp`:

```cpp
// BambuStudio/src/libslic3r/Calib.hpp:14-25
enum class CalibMode : int {
    Calib_None = 0,
    Calib_PA_Line,
    Calib_PA_Pattern,
    Calib_PA_Tower,
    Calib_Auto_PA_Line,
    Calib_Flow_Rate,
    Calib_Temp_Tower,
    Calib_Vol_speed_Tower,
    Calib_VFA_Tower,
    Calib_Retraction_tower
};

// BambuStudio/src/libslic3r/Calib.hpp:37-45
struct Calib_Params
{
    Calib_Params() : mode(CalibMode::Calib_None){}
    int extruder_id = 0;
    bool has_bowden_extruder = false;
    double start, end, step;
    bool print_numbers = false;
    CalibMode mode;
};
```

### 2.2 Slicer Connection and In-Memory Execution

In the GUI, calibration dialogs (`src/slic3r/GUI/calib_dlg.cpp`) configure a `Calib_Params` instance and call plater calibration methods (`src/slic3r/GUI/Plater.cpp`). The plater then passes the parameters directly into the in-memory `Print` object:

```cpp
// BambuStudio/src/slic3r/GUI/Plater.cpp:21316-21317 (Flowrate)
Calib_Params params;
params.mode = CalibMode::Calib_Flow_Rate;
p->background_process.fff_print()->set_calib_params(params);

// BambuStudio/src/slic3r/GUI/Plater.cpp:21382 (Temperature)
p->background_process.fff_print()->set_calib_params(params);

// BambuStudio/src/slic3r/GUI/Plater.cpp:21485 (Volumetric Speed)
p->background_process.fff_print()->set_calib_params(new_params);

// BambuStudio/src/slic3r/GUI/Plater.cpp:21544 (Retraction)
p->background_process.fff_print()->set_calib_params(params);

// BambuStudio/src/slic3r/GUI/Plater.cpp:21615 (VFA)
p->background_process.fff_print()->set_calib_params(params);
```

During G-code export (`src/libslic3r/GCode.cpp:4747-4769`), the slicer queries `print.calib_mode()` and `print.calib_params()` on every layer change:

```cpp
// BambuStudio/src/libslic3r/GCode.cpp:4747-4769
if (print.calib_mode() == CalibMode::Calib_PA_Tower) {
    gcode += writer().set_pressure_advance(print.calib_params().start + static_cast<int>(print_z) * print.calib_params().step);
}
else if (print.calib_mode() == CalibMode::Calib_Temp_Tower) {
    auto offset = static_cast<unsigned int>(print_z / 10.001) * 5;
    gcode += writer().set_temperature(print.calib_params().start - offset);
}
else if (print.calib_mode() == CalibMode::Calib_Vol_speed_Tower) {
    auto _speed = print.calib_params().start + print_z * print.calib_params().step;
    m_calib_config.set_key_value("outer_wall_speed", new ConfigOptionFloatsNullable({ std::round(_speed) }));
}
else if (print.calib_mode() == CalibMode::Calib_VFA_Tower) {
    auto _speed = print.calib_params().start + std::floor(print_z / 5.0) * print.calib_params().step;
    m_calib_config.set_key_value("outer_wall_speed", new ConfigOptionFloatsNullable({ std::round(_speed) }));
}
else if (print.calib_mode() == CalibMode::Calib_Retraction_tower) {
    auto _length = print.calib_params().start + std::floor(std::max(0.0, print_z - 0.4)) * print.calib_params().step;
    DynamicConfig _cfg;
    _cfg.set_key_value("retraction_length", new ConfigOptionFloatsNullable{_length});
    writer().config.apply(_cfg);
    sprintf(buf, "; Calib_Retraction_tower: Z_HEIGHT: %g, length:%g\n", print_z, _length);
    gcode += buf;
}
```

### 2.3 CLI Scope and Lack of Calibration Support

The BambuStudio CLI options are defined in `src/libslic3r/PrintConfig.cpp` (`CLIActionsConfigDef`, `CLITransformConfigDef`, `CLIMiscConfigDef`: lines 9941–10447) and parsed in `src/BambuStudio.cpp` (`CLI::setup`, line 8397; `CLI::run`, line 1527).

The CLI accepts actions (`--slice`, `--export-3mf`, `--export-slicedata`, `--export-png`), config presets (`--load-settings`, `--load-filaments`), and basic geometric transforms (`--scale`, `--rotate`, `--orient`, `--arrange`, `--clone-objects`).

**There is no CLI option for `CalibMode`, `calib_params`, `start`, `step`, `end`, or per-object parameter maps.** When any 3MF or STL is passed to the CLI via `--slice`, the slicer operates in standard mode where `print.calib_mode()` is `CalibMode::Calib_None`.

---

## 3. Deep Dive Per Calibration Test

### 3.1 Filament Flow Rate (Pass 1 and Pass 2)

- **Bundled files:**
  - `resources/calib/filament_flow/flowrate-test-pass1.3mf`
  - `resources/calib/filament_flow/flowrate-test-pass2.3mf`
- **GUI Preparation Evidence:**
  - `src/slic3r/GUI/Plater.cpp:21210-21318` (`Plater::calib_flowrate`)
  - `src/slic3r/Utils/CalibUtils.cpp:800-943` (`CalibUtils::calib_flowrate`)
- **3MF File Inspection:**
  Direct inspection of `3D/3dmodel.model` inside `flowrate-test-pass1.3mf` reveals 10 objects: `Title`, `flowrate_0`, `flowrate_10`, `flowrate_15`, `flowrate_20`, `flowrate_5`, `flowrate_m10`, `flowrate_m15`, `flowrate_m20`, `flowrate_m5`.
  The string `print_flow_ratio` **does not exist anywhere inside the 3MF package**.
- **Dynamic Logic in C++:**
  The GUI dynamically iterates over each loaded object, parses the modifier from the object name string, and injects `print_flow_ratio` into each object's private configuration:
  ```cpp
  // Plater.cpp:21280-21285 and CalibUtils.cpp:898-903
  std::string obj_name = _obj->name;
  obj_name = obj_name.substr(9);
  if (obj_name[0] == 'm') obj_name[0] = '-';
  auto modifier = stof(obj_name);
  _obj->config.set_key_value("print_flow_ratio", new ConfigOptionFloat(1.0f + modifier / 100.f));
  ```
  It also rescales the objects along Z to guarantee exactly 7 layers based on the nozzle diameter:
  ```cpp
  // Plater.cpp:21244 and CalibUtils.cpp:844
  float zscale = (first_layer_height + 6 * layer_height) / 1.4;
  for (auto _obj : model().objects) _obj->scale(1, 1, zscale);
  ```
  Finally, `CalibMode::Calib_Flow_Rate` is set, which `GCode.cpp:7352` checks to exempt `print_flow_ratio` from the filament max volumetric speed cap so that print speed remains constant across all calibration blocks.
- **CLI Reproducibility:**
  Because the per-object flow ratio modifiers are **not stored in the 3MF**, passing `flowrate-test-pass1.3mf` to `--slice` causes the CLI to slice all 10 blocks with the identical default flow ratio (1.0). The resulting print produces 10 identical blocks with zero flow variation, rendering the test entirely useless.
- **Verdict:** **Supported by CLI: NO**.

---

### 3.2 Pressure Advance (Pattern)

- **Bundled file:** `resources/calib/pressure_advance/pa_pattern.3mf`
- **GUI Preparation Evidence:**
  - `src/slic3r/GUI/Plater.cpp:21100-21145` (`Plater::_calib_pa_pattern`)
  - `src/slic3r/Utils/CalibUtils.cpp:945-991` (`CalibUtils::calib_pa_pattern`)
  - `src/libslic3r/Calib.cpp:498-808` (`CalibPressureAdvancePattern`)
- **Dynamic Logic in C++:**
  The pattern is not stored as static geometry. In the GUI, `CalibPressureAdvancePattern::generate_custom_gcodes` builds custom toolpaths with embedded `M900 K...` overrides dynamically based on bed dimensions, nozzle diameter, filament type, and user range. It resizes the handle geometry in memory via GUI gizmos (`giz_obj_manip.on_change("size", ...)`: `Plater.cpp:21125-21127`) and positions it at the bed center.
- **CLI Reproducibility:**
  The CLI cannot run `CalibPressureAdvancePattern` or generate the custom G-code sequence. Slicing the 3MF directly only slices a static template with unadapted hardcoded coordinates and uninitialized extruder tags (`extruder="-858993460"`).
- **Verdict:** **Supported by CLI: NO**.

---

### 3.3 Pressure Advance (Tower)

- **Bundled files:** `resources/calib/pressure_advance/tower.stl`, `tower_with_seam.stl`
- **GUI Preparation Evidence:**
  - `src/slic3r/GUI/Plater.cpp:21147-21189` (`Plater::_calib_pa_tower`)
  - `src/libslic3r/GCode.cpp:4747-4749`
- **Dynamic Logic in C++:**
  The GUI trims the tower model to match the requested range:
  ```cpp
  // Plater.cpp:21178-21182
  auto new_height = std::ceil((params.end - params.start) / params.step) + 1;
  std::array<Vec3d, 4> plane_pts = get_cut_plane(obj_bb, new_height);
  cut(0, 0, plane_pts, ModelObjectCutAttribute::KeepLower);
  ```
  During slicing, `GCode.cpp:4748` emits:
  ```cpp
  gcode += writer().set_pressure_advance(print.calib_params().start + static_cast<int>(print_z) * print.calib_params().step);
  ```
- **CLI Reproducibility:**
  The CLI has no mesh cut command and cannot set `Calib_Params`. Slicing `tower.stl` produces a generic hollow tower with constant PA.
- **Verdict:** **Supported by CLI: NO**.

---

### 3.4 Pressure Advance (Line and Auto PA Line)

- **Bundled files:**
  - `resources/calib/pressure_advance/pressure_advance_test.stl`
  - `resources/calib/pressure_advance/auto_pa_line_single.3mf`
  - `resources/calib/pressure_advance/auto_pa_line_dual.3mf`
- **GUI Preparation Evidence:**
  - `src/libslic3r/Calib.cpp:407-495` (`CalibPressureAdvanceLine`)
  - `src/libslic3r/GCode.cpp:3121-3140`, `3503-3509`
  - `src/slic3r/Utils/CalibUtils.cpp:1151-1245` (`CalibUtils::calib_auto_pa_line`)
- **Dynamic Logic in C++:**
  - Manual PA Line bypasses normal slicing toolpaths entirely: `CalibPressureAdvanceLine` synthesizes lines and numbers directly into the G-code stream via `GCode.cpp:3123`.
  - Auto PA Line (`auto_pa_line_single.3mf`) configures LiDAR scan paths in `CalibUtils.cpp:993-1100`, sets `CalibMode::Calib_Auto_PA_Line`, and issues printer execution commands over MQTT.
- **CLI Reproducibility:**
  The CLI cannot trigger `CalibPressureAdvanceLine` or execute closed-loop LiDAR calibration routines.
- **Verdict:** **Supported by CLI: NO**.

---

### 3.5 Temperature Tower

- **Bundled file:** `resources/calib/temperature_tower/temperature_tower.stl`
- **GUI Preparation Evidence:**
  - `src/slic3r/GUI/Plater.cpp:21320-21383` (`Plater::calib_temp`)
  - `src/slic3r/GUI/calib_dlg.cpp:383-397`
  - `src/libslic3r/GCode.cpp:4750-4753`
- **Dynamic Logic in C++:**
  The GUI trims unused blocks from both top and bottom of the STL using `cut()` (`Plater.cpp:21367, 21378`), sets initial nozzle temperatures in config, and passes `params.mode = CalibMode::Calib_Temp_Tower`.
  On each layer change in `GCode.cpp:4751-4752`:
  ```cpp
  auto offset = static_cast<unsigned int>(print_z / 10.001) * 5;
  gcode += writer().set_temperature(print.calib_params().start - offset);
  ```
- **CLI Reproducibility:**
  The CLI cannot trim the model or apply `set_temperature` per 10mm block. Slicing with CLI produces a tower printed at a single constant temperature.
- **Verdict:** **Supported by CLI: NO**.

---

### 3.6 Retraction Tower

- **Bundled file:** `resources/calib/retraction/retraction_tower.stl`
- **GUI Preparation Evidence:**
  - `src/slic3r/GUI/Plater.cpp:21488-21545` (`Plater::calib_retraction`)
  - `src/libslic3r/GCode.cpp:4762-4769`
- **Dynamic Logic in C++:**
  Mesh height is trimmed to range via `cut()` (`Plater.cpp:21538`). `GCode.cpp:4763-4766` modifies `retraction_length` in the writer config at each layer Z.
- **CLI Reproducibility:**
  CLI cannot modulate retraction distance per layer; produces a tower with uniform retraction.
- **Verdict:** **Supported by CLI: NO**.

---

### 3.7 VFA (Vertical Fine Artifacts) Tower

- **Bundled file:** `resources/calib/vfa/VFA.stl`
- **GUI Preparation Evidence:**
  - `src/slic3r/GUI/Plater.cpp:21547-21616` (`Plater::calib_VFA`)
  - `src/libslic3r/GCode.cpp:4758-4761`
- **Dynamic Logic in C++:**
  Mesh is trimmed via `cut()` (`Plater.cpp:21609`). `GCode.cpp:4759-4760` updates `outer_wall_speed` in `m_calib_config` for every 5mm height block.
- **CLI Reproducibility:**
  CLI cannot alter wall speed per 5mm height step; produces a tower printed at uniform speed.
- **Verdict:** **Supported by CLI: NO**.

---

### 3.8 Volumetric Speed Test

- **Bundled file:** `resources/calib/volumetric_speed/SpeedTestStructure.step`
- **GUI Preparation Evidence:**
  - `src/slic3r/GUI/Plater.cpp:21385-21486` (`Plater::calib_max_vol_speed`)
  - `src/libslic3r/GCode.cpp:4754-4757`
- **Dynamic Logic in C++:**
  Mesh is scaled to bed width (`Plater.cpp:21415`) and cut to height (`Plater.cpp:21473`). `new_params` converts volumetric flow into linear speed steps. `GCode.cpp:4755-4756` continuously updates `outer_wall_speed` across layers.
- **CLI Reproducibility:**
  CLI cannot calculate or apply layer-by-layer speed ramps.
- **Verdict:** **Supported by CLI: NO**.

---

## 4. MCP Server Implementation Decision

The task specification explicitly defines the rule:
> *Only for tests where research says the CLI result is genuinely correct: add a tool `prepare_calibration(...)`. If NO test is genuinely CLI-correct, do not add the tool - say so in docs and report. Never fake a calibration that would print without the intended parameter variation.*

Based on the definitive source code evidence documented above:
1. **No test is genuinely CLI-correct.** Slicing any of the bundled calibration assets through the CLI fails to apply the necessary parameter variations (flow ratio modifiers, temperature steps, PA steps, retraction steps, speed ramps).
2. Slicing these files with the existing `slice_model` CLI pipeline would mislead users with static, non-functional calibration prints.
3. Therefore, **`prepare_calibration` has not been implemented**, adhering strictly to the safety and correctness criteria.
4. Users wishing to run calibrations must use the official BambuStudio GUI where the in-memory calibration wizard and C++ runtime engines are available.
