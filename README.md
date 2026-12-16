# ad-to-kicad-lib

Altium Designer (`.SchDoc` / `.PcbDoc`) → **KiCad 10** 原理图符号库（`.kicad_sym`）与 PCB 封装库（`.pretty/*.kicad_mod`）自动化转换工具与 Agent Skill，零第三方 Python 依赖，内置 QA 校验门禁与可视化渲染预览。

> **Zero-dependency Python CLI + Cross-Agent Skill (`SKILL.md`)** for converting Altium Designer `.SchDoc` and `.PcbDoc` files into clean, ready-to-import KiCad 10 symbol and footprint libraries.

---

## 1. 转换原理（混合架构）

- **原理图符号（纯 Python 解析 OLE2 二进制流）**：
  - KiCad 10 的 `kicad-cli` 目前只支持 PCB 导入（`pcb import --format altium`），不提供 CLI 级 `.SchDoc` 符号导出。
  - [scripts/ad2kicad.py](./scripts/ad2kicad.py) 直接读取 `.SchDoc` 的 OLE2 复合文档结构（FAT / DIFAT / MiniFAT）及 `FileHeader` 流，兼容大小写混合键名与 `*_FRAC` 小数坐标，提取矩形（`RECORD=14`）、多段线/多边形（`RECORD=6/7`）、直线（`RECORD=13`）、圆/椭圆（`RECORD=8`）、圆弧（`RECORD=12`）与全部引脚（`RECORD=2`），生成 KiCad 10 `20251024` 格式 `.kicad_sym`，再经 `kicad-cli sym upgrade --force` 标准化保存。
- **PCB 封装（`kicad-cli` 官方导入 + 库级标准化清洗）**：
  - 调用 KiCad 10 官方 `kicad-cli pcb import --format altium` 解析焊盘堆栈、阻焊/钢网外扩（`solder_mask_margin` / `solder_paste_margin`）及自定义焊膏多边形。
  - 从导出的 `.kicad_pcb` 提取目标 `(footprint ...)`，剥离板级实例属性（`(at ...)`、`(path ...)`、`(net ...)`），还原单板旋转下的焊盘本地角度，规范化 `F.SilkS`（最小线宽）、`F.Fab`（体轮廓 + `${REFERENCE}`）与 `F.CrtYd`（自动映射机械层外框并合并共线分段，或外扩 `0.25 mm` 合成），最后调用 `kicad-cli fp upgrade --force` 标准化保存为 `.kicad_mod`。

---

## 2. 标准 6 步工作流

```mermaid
flowchart TD
    S1["1. 检查资料与变更记录<br/>核对 Revision History / Datasheet"] --> S2["2. 检查 AD 源文件清单<br/>python ad2kicad.py inspect"]
    S2 --> S3["3. 一键转换与标准化升级<br/>python ad2kicad.py convert --preview"]
    S3 --> S4["4. 自动化 QA 门禁校验<br/>焊盘比对 / 丝印间距 / 引脚映射 / 栅格"]
    S4 --> S5{"5. 目视审查<br/>preview.png & fp_large.png"}
    S5 -->|有误或需调参| S3
    S5 -->|全部通过| S6["6. 交付并导入 KiCad 10<br/>管理符号库 & 封装库"]
```

---

## 3. 核心转换规则与工程细节

| 转换环节 | Altium Designer 规则 | KiCad 10 目标规范 | 本工具处理方式 |
| :--- | :--- | :--- | :--- |
| **原理图 Y 轴方向** | Y+ 朝上，1 单位 = 10 mil = `0.254 mm` | Y+ 朝上，单位 `mm` | 乘 `0.254` 并按 `10` 单位（`2.54 mm`）整数倍居中平移，保留 100 mil 栅格对齐 |
| **原理图引脚锚点** | `LOCATION.X/Y` 在**符号框边缘** | `(at tx ty angle)` 在**外端接线尖端**，朝向框内 | 根据 `PINCONGLOMERATE` 朝向向外推出引脚长度 `L`（默认 `5.08 mm`），角度 `0/90/180/270` |
| **上划线（低电平有效）** | `R\E\S\E\T\` 反斜杠后缀 | `~{RESET}` | 自动转换为 KiCad 上划线语法 |
| **多单元锁（Part A/B/C/D）** | 异构多 Part 器件 | 必须带 `(property "ki_locked" "")` | 多 Part 器件自动注入 `ki_locked`，防止原理图编辑器误互换单元 |
| **PCB Y 轴与板级旋转** | Y+ 朝上；单板摆放带 `(at x y rot)` | Y+ 朝下；库封装 `rot = 0` | `kicad-cli pcb import` 转换坐标，提取时扣除板级 `fp_rot` 恢复焊盘本地朝向 |
| **Mechanical 层与 `F.CrtYd`** | 常绘于 `Mech5` / `Mech1` / `Mech15`，偶有共线分段 | 统一使用 `F.CrtYd`（`0.05 mm`） | 仅当机械层外框包络焊盘时映射为 `F.CrtYd` 并合并共线线段；本体尺寸轮廓转入 `F.Fab`，缺失庭院层时按焊盘+丝印外扩 `0.25 mm` 合成 |
| **丝印避让与线宽** | 偶见 `0.10 mm` 细丝印 | 建议 `F.SilkS >= 0.12 mm`，严禁压焊盘开窗 | 自动抬升 `F.SilkS` 最小线宽至 `0.12 mm`，并校验其到所有焊盘 `F.Mask` 的最小距离 |

---

## 4. 环境要求与安装

- **Python 3.10+**（仅使用标准库，无需 `pip install`）
- **KiCad 10+**（需可找到 `kicad-cli`，支持 Windows / Linux / macOS；可通过 `--kicad-cli` 指定路径）
- **可选可视化渲染**：本地若安装 Microsoft Edge 或 Google Chrome，传入 `--preview <dir>` 时会自动导出 SVG 并渲染 `preview.png` 与 `fp_large.png`。

### 作为 Agent Skill 安装

将本仓库克隆到全局通用技能目录 `~/.agents/skills/ad-to-kicad-lib`（按需链接到 `~/.claude/skills`、`~/.codex/skills`、`~/.gemini/config/skills`）：

```bash
git clone https://github.com/YonimoC/ad-to-kicad-lib.git ~/.agents/skills/ad-to-kicad-lib
```

---

## 5. 命令行用法

### 1) 探测 AD 文件中的器件与封装清单
```powershell
python scripts/ad2kicad.py inspect `
  --sch "path/to/part.SchDoc" `
  --pcb "path/to/footprint.PcbDoc"
```

### 2) 一键转换 + CLI 升级 + QA 校验 + 预览导出
> 建议将 `--preview` 指向临时目录，保证交付目录 `--out` 中仅保留干净的 `.kicad_sym` 和 `.pretty/`。

```powershell
python scripts/ad2kicad.py convert `
  --sch "path/to/part.SchDoc" `
  --pcb "path/to/footprint.PcbDoc" `
  --out "path/to/Part_KiCad" `
  --name "MyModule" `
  --component "MyModule" `
  --footprint "MyModule" `
  --keywords "Module Alias1 Alias2" `
  --preview "/tmp/ad2kicad_preview"
```

### 3) 单独复检已有 KiCad 库
```powershell
python scripts/ad2kicad.py verify `
  --sym "path/to/MyModule.kicad_sym" `
  --mod "path/to/MyModule.pretty/MyModule.kicad_mod" `
  --pcb-ref "path/to/footprint.PcbDoc"
```

### 常用可选参数
- `--pin-pitch 2.54` / `keep`：将原本 5.08 mm 稀疏间距自动紧凑到 2.54 mm 标准栅格并重算协调框体尺寸（默认 `2.54`；传入 `keep` 则保留原 AD 间距）。
- `--pin-length auto`：按 AD 原引脚长度生成（默认 `5.08` mm 即 200 mil）。
- `--electrical-mode preserve`：保留 AD 电气类型映射（默认 `passive` 以避免第三方库未标电源脚导致的误报 ERC 错误）。
- `--courtyard-layer User.1` / `none`：显式指定机械层映射或关闭庭院层合成（默认 `auto`）。

---

## 6. QA 验收标准清单

- [ ] `kicad-cli sym upgrade --force` 与 `kicad-cli fp upgrade --force` 均以退出码 `0` 完成。
- [ ] **焊盘保真度**：与原始 `kicad-cli pcb import` 逐焊盘比对，坐标误差 `max_xy_err <= 0.0001 mm`、尺寸误差 `max_wh_err <= 0.0001 mm`。
- [ ] **丝印安全间距**：`F.SilkS` 到任意焊盘 `F.Mask` 外框的边缘距离 `edge_min >= 0`（推荐 `>= 0.10 mm`）。
- [ ] **Pin ↔ Pad 双射一致性**：符号引脚编号集合与封装焊盘编号集合完全一致，无漏脚、重脚或编号错位。
- [ ] **栅格与排版**：原理图引脚端点落在 `2.54 mm` 栅格上；目视检查 `preview.png` 与 `fp_large.png`，确认字符无重叠、Pin 1 标识与斜角对齐。
- [ ] **交付目录洁净**：`--out` 目录下仅包含 `<name>.kicad_sym` 和 `<name>.pretty/<name>.kicad_mod`。

---

## 7. 导入 KiCad 10

1. **符号库**：KiCad 主界面或原理图编辑器 → **Preferences → Manage Symbol Libraries（管理符号库）** → 添加库名（建议与 `--name` 一致）并指向生成的 `.kicad_sym` 文件。
2. **封装库**：**Preferences → Manage Footprint Libraries（管理封装库）** → 添加同名库并指向生成的 `.pretty` 文件夹。
   - 若将库名设为与符号 `Footprint` 属性前缀一致，放置符号后即可自动关联对应封装。

## License

[MIT](./LICENSE)
