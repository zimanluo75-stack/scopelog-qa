# ScopeLog QA

在画频谱或做导数、积分之前，先检查 CSV **实际记录的时间戳**。ScopeLog QA 按原行序核查时间戳是否严格递增，统计正采样间隔，把跳点定位到 CSV 行，并给出带有证据的名义采样率候选。仅使用 Python 3.10+ 标准库，无需安装依赖、登录或联网。

## 运行

在项目目录执行。Windows 可把 `python` 换成 `py -3`。

```bash
python -m scopelog_qa examples/regular_seconds.csv
python -m scopelog_qa examples/gaps_ms_semicolon.csv --json
python -m scopelog_qa examples/invalid_order.csv
python -m unittest discover -s tests -v
```

| 合成例子 | 预期结果 | 退出码 |
|---|---|---:|
| `regular_seconds.csv` | 100 Hz 候选，所有间隔落在参考带内 | 0 |
| `gaps_ms_semicolon.csv` | 100 Hz 候选，1 段 50 ms 长间隔 | 1 |
| `invalid_order.csv` | 1 次重复、1 次倒退、1 行时间戳为空 | 2 |

退出码：`0` 未发现所设规则下的异常；`1` 有时序告警；`2` 数据有错误或输入无法读取。调用脚本时别把退出码 1 当作工具故障。JSON 输出可重定向保存，源 CSV 始终只读。

## 检查自己的文件

```bash
python -m scopelog_qa session.csv --timestamp timestamp_Sampling --unit ms --delimiter semicolon --expected-hz 100 --json
```

- 文件需要一个表头，数据是逗号或分号分隔的数值时间戳；支持 CSV 引号、空白行、UTF-8 BOM。其它编码可显式设定，例如 `--encoding gb18030`；分号导出的逗号小数用 `--decimal-mark comma`。
- 首选按明确的表头找时间戳列，例如 `timestamp_s`、`Time (ms)`。出现多列时用 `--timestamp COLUMN` 指定。缺少可识别的单位后缀，就用 `--unit s|ms|us|ns`；不按数字大小猜单位。工具不会把另一行表头当作样本；请将有重复或多层表头的原文件另存一份单表头 CSV。
- `--expected-hz` 是外部已知的采样率。设定后仍独立报告观测候选率，只用指定频率作为判断异常的参考。
- 默认允许相对误差 5%，长间隔阈值为参考周期的 1.5 倍。分别用 `--jitter-rel` 和 `--gap-factor` 调整；`--abs-tol-s` 可补偿时间戳量化误差。`--max-issues` 只限制列出的示例行数，不改变统计。

## 读懂结果

1. 时间戳比较保留输入顺序。重复或倒退是错误；缺值、无法解析的值、字段数不符是无效行。两条有效记录之间有无效行时，仍检查有效记录的先后关系，但不把跨过无效行的间隔纳入采样统计。行号是原文件物理行号，允许引号内换行。
2. 对至少 3 个相邻有效记录形成的正间隔，用 `1 / median(Δt)` 给出观测候选率。无指定参考时，用正间隔的中位数作参考；否则用 `1 / expected_hz`。间隔不足时不估频。
3. 容差为 `max(绝对容差, 相对容差 × 参考周期)`。超过容差带的间隔会标为短间隔、偏长间隔或长间隔；长间隔还须达到设定倍数。带内比例低于 80% 标为支持较弱。中位绝对偏差（MAD）和 5/95 分位数可帮助判断离散程度。
4. **长间隔本身不是丢样或丢包证据**，也可能是暂停、时间戳口径变化或定时并不均匀。工具不重排、不补点、不重采样、不校准时钟，也不认定数据可以直接做普通 FFT。若来源是主机到达时间而非采样时刻，结论只针对到达时间。

精度与范围：时间戳在相减和统计完成后才转为浮点输出，避免常见纳秒纪元整数转浮点时丢精度。当前版为精确中位数保留正间隔，内存随记录数增长；不能直接解析日期时间、多个表头或多时钟的混编文件。可信时间戳口径和采样配置仍需从导出设置核实。

## 示例来源和维护

所有示例均为程序合成，不含真实实验或个人信息。用 `python examples/generate_examples.py --output-dir examples` 可按相同内容重建。后续开发见 [维护路线](MAINTENANCE.md)。
