# LiveScribe – Hardware

The analog front end between the microphone and the Pico:

- A MAX4466 microphone module picks up speech.
- A second-order band-pass filter removes rumble below about 95 Hz and limits the bandwidth to about 3.6 kHz.
- The filter re-centres the signal at mid-supply (1.65 V) for the Pico's ADC on GPIO26.

The whole circuit, including the Pico, sits on one two-layer through-hole PCB.

```
              3V3 A (filtered supply)
                   │
MAX4466 ──JP101──► High-pass ──JP102──► Low-pass ──JP103──► GPIO26 / ADC0 (Pico)
module             ~95 Hz, Q 0.71        ~3.6 kHz, Q 0.71
(J201)             U101A                 U101B
                         both referenced to Vbias = 1.65 V
```

---

## 1. Where the design files are

| Path | Contents |
|---|---|
| `libraries/Filter_simulation/Filter_simulation.kicad_pro` | **The final KiCad project.** Open this one. |
| `libraries/Filter_simulation/top_view.kicad_sch` | Top-level sheet: Pico, MAX4466 header, supply filter |
| `libraries/Filter_simulation/Filter_simulation.kicad_sch` | "Filters" sheet: bias network, high-pass and low-pass stages |
| `libraries/Filter_simulation/Filter_simulation.kicad_pcb` | Final PCB layout |
| `libraries/Filter_simulation/LiveScribe_gerbers.zip` | Gerber and drill files sent for fabrication (also unzipped next to it) |
| `libraries/Filter_simulation/SupplyNetwork.*`, `analog_supply.kicad_sch` | Earlier, separate supply-filter design; not on the final board |
| `../Signals_Project/Final Schematic/` | Copy of the final schematic sheets, for reference. The top sheet's link points to `Filter_simulation.kicad_sch`, but the filter sheet there is named `Filters.kicad_sch`, so it opens without the filters. |
| `scripts/design_filter.py` | Searches standard R/C values for Sallen-Key filters with a target cutoff and Q |
| `scripts/Low_Pass_Cutoff_Simulation.ipynb` | Colab notebook: how the low-pass cutoff and sampling rate affect Whisper's word error rate |
| `bom.csv` | Early parts list (out of date, see section 5) |

`schematic/` and `pcb/` are empty placeholders.

---

## 2. Circuit

### Supply filter (top sheet)

The Pico's 3V3 output feeds the analog section through:

- **JP201**, a solder jumper in series;
- **R201** (100 Ω);
- **C202** (100 µF) and **C201/C203** (0.1 µF) to ground.

That forms an RC low-pass at about 16 Hz, which keeps digital switching noise from the Pico off the analog supply (**3V3 A**). The MAX4466 module and the op-amp both run from 3V3 A.

### Microphone (J201)

A 3-pin socket for the MAX4466 electret module: pin 1 OUT, pin 2 GND, pin 3 VCC. The module has its own adjustable-gain preamp, and its output already sits at about VCC/2.

### Bias network

**R105/R106** (10 kΩ / 10 kΩ) divide 3V3 A down to **Vbias = 1.65 V**, decoupled by **C105** (4.7 µF). Both filter stages are referenced to Vbias, so the signal reaching the ADC is centred in its 0–3.3 V range.

### High-pass filter (U101A)

A unity-gain Sallen-Key stage:

- C101 (0.15 µF) and C102 (0.047 µF) in series;
- R104 (12 kΩ) feeding back from the output;
- R103 (33 kΩ) to Vbias.

**f_c = 1 / (2π√(R103·R104·C101·C102)) ≈ 95 Hz, Q ≈ 0.71 (Butterworth).** It removes handling noise, mains hum harmonics and the DC offset of the mic module. C101 also AC-couples the mic.

### Low-pass / anti-aliasing filter (U101B)

A unity-gain Sallen-Key stage:

- R101 (180 kΩ) and R102 (10 kΩ) in series;
- C104 (3.3 nF) feeding back from the output;
- C103 (0.33 nF) to Vbias.

**f_c ≈ 3.6 kHz, Q ≈ 0.71.** It keeps the speech band (vowel formants up to about 3 kHz) and attenuates noise above it before the 16 kHz ADC, whose Nyquist limit is 8 kHz. At 8 kHz a second-order filter gives only about 14 dB of attenuation. The notebook in `scripts/` compares this with other options.

### Stage jumpers

**JP101–JP103** are solder jumpers, closed by default, between the mic, the two filter stages and the ADC. Cut one to probe a stage on its own or to inject a test signal. **JP201** does the same for the analog supply, for example to measure its current.

### ADC connection

The low-pass output goes through JP103 to **GPIO26 / ADC0**, which is `ADC_CHANNEL 0` in the firmware. The Pico's GND and AGND pins are tied together. `ADC_VREF` is left at the Pico's on-board reference.

---

## 3. PCB

- 2 layers, **54.6 × 70.1 mm**.
- All through-hole parts: axial resistors, disc and radial capacitors.
- The op-amp sits in a **DIP-8 socket**, and the Pico in a standard module footprint.
- The MAX4466 module plugs into a 3-pin socket.
- Fully routed, with a GND pour and a Vbias pour. KiCad's DRC reports no unconnected pads.

To regenerate fabrication files: open the project, then in the PCB editor use **File → Fabrication Outputs → Gerbers** (plus the drill file), and zip the output.

---

## 4. Filter design tools

From the repository root:

```powershell
# from: LiveScribe/
py hardware/scripts/design_filter.py
```

This prints the five best standard-value R/C combinations for a Sallen-Key low-pass and high-pass. Edit `low_cutoff`, `high_cutoff` and `quality_factor` at the top of the script to change the targets. It uses only the Python standard library.

`Low_Pass_Cutoff_Simulation.ipynb` is meant for Google Colab (Runtime → Run all). It does two experiments:

1. It filters audiobook speech at several low-pass cutoffs and measures how many words Whisper gets wrong.
2. It compares sampling at 16 kHz directly with sampling at 48 kHz and then downsampling, when there is high-frequency noise.

---

## 5. Parts list

These values are taken from the final schematic.

| Ref | Value | Function |
|---|---|---|
| A201 | Raspberry Pi Pico | Microcontroller and ADC |
| J201 | 1×3 socket | MAX4466 microphone module |
| U101 | Dual op-amp, DIP-8 (socketed) | High-pass (A) and low-pass (B) stages |
| R101 | 180 kΩ | Low-pass |
| R102 | 10 kΩ | Low-pass |
| R103 | 33 kΩ | High-pass |
| R104 | 12 kΩ | High-pass |
| R105, R106 | 10 kΩ | Vbias divider |
| R201 | 100 Ω | Supply filter |
| C101 | 0.15 µF | High-pass / input coupling |
| C102 | 0.047 µF | High-pass |
| C103 | 0.33 nF | Low-pass |
| C104 | 3.3 nF | Low-pass |
| C105 | 4.7 µF | Vbias decoupling |
| C201, C203 | 0.1 µF | Supply decoupling |
| C202 | 100 µF | Supply filter |
| JP101–JP103, JP201 | Solder jumper (closed) | Stage and supply isolation |

The schematic doesn't name a specific op-amp. It needs to work from a single 3.3 V supply with rail-to-rail input and output.

`bom.csv` is from an earlier design iteration (a 120 Hz / 496 Hz filter pair from `design_filter.py`) and does not match the board.
