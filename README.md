# model-sunset-check

大模型型号关停检查。OpenAI 在 **2026-12-11** 关停 gpt-5、gpt-5-mini、gpt-5-nano、gpt-5-pro、o3、o3-pro，之后标准 API 不再接受这些型号的请求。Google 从 2026-12-01 起把发给 gemini-2.5-pro 的请求自动转给 gemini-3.8-flash，接口不报错，但回答换了模型，计费也按新模型算。

**2026-12-05 补了国内厂商**（数据都取自官方页面，见 `data/sunset_table.json` 每条的 source）：

| 关停日 | 厂商 | 型号 | 到期行为 |
|---|---|---|---|
| 2026-12-30 | 腾讯云开发 CloudBase | `hy3` | 自动切到 `hy4-flash`，按新模型计费；`hunyuan-v3` provider 同时下线 |
| 2026-12-30 | 腾讯云开发 CloudBase | `hunyuan-t1-vision-20250916`、`hy-vision-2.0-instruct`、`hy-role`、`hunyuan-role-latest` | 不自动切换，调用失败 |
| 2027-01-19 | 阿里云百炼 | `qwen3.5-plus` 及其两个快照、`qwen3.5-397b-a17b` | 调用失败 |
| 2027-01-22 | 火山方舟 | `doubao-seed-2-0-pro-260215` | 推荐换 `doubao-seed-2-1-lite-260915`；自定义推理接入点要先开通替代模型，否则切换后报错 |
| **2027-03-01** | **阿里云百炼** | **`qwen-plus`、`qwen-max`、`qwen-flash`、`qwen-long`、`qwen-plus-latest`、`text-embedding-v1`、`text-embedding-v2`** 等 169 个（全地域），另有 2 个只在美东部署下线 | 2026-12-30 停止新购；停止服务后按量付费调用失败 |

百炼这批最要紧：`qwen-plus`、`qwen-max` 是大量教程、Dify/LangChain 示例里的默认写法；`text-embedding-v1/v2` 换型号后向量维度和分布都变，知识库要全部重新生成向量，不能只改一行配置。百炼是按快照逐个列名单的，所以表里给这几家加了 `exact_only`：没列进名单的新快照（比如某个 `qwen-plus-2026-…`）不会被误报。

这个小工具做四件事，全部离线完成：

1. 自带一张弃用表（型号、关停日、官方推荐的替代型号、来源链接、核对日期），单独放在 `data/sunset_table.json` 里，方便更新。
2. 扫描你的代码和配置，列出用到的将关停型号，并算出离关停还剩几天。
3. 读一份调用日志，按官方单价估算换型号前后的账单。官方页面上查不到单价的标“待核”，不会去猜。
4. 给一份样本和新旧两个型号名，生成回归对比的任务清单和结果模板。**它不调用任何模型接口**，不会替你花钱。

只用 Python 标准库（3.8 及以上），不用装依赖。

## 遇到这些报错或现象，多半就是这件事

| 你看到的 | 原因 | 先跑 |
|---|---|---|
| `Error code: 404` + ``The model `gpt-5-mini` does not exist or you do not have access to it.``，`code` 是 `model_not_found`（换成 `o3`、`gpt-5` 等同理） | 2026-12-11 起 OpenAI 关停 gpt-5、gpt-5-mini、gpt-5-nano、gpt-5-pro、o3、o3-pro，标准 API 不再接受这些型号 | `python sunset_check.py scan ./项目`，把写死型号名的每一处找出来，连同官方推荐的替代型号 |
| 12-15 起建不了微调任务、控制台 Fine-tuning 页不见了 | OpenAI 自助微调 API 2026-12-15 停收新任务（原定 2027-01-06，提前约 3 周），`/v1/fine_tuning` 的 jobs、checkpoints 权限、alpha/graders、model_limits 一起下线；已有 `ft:` 模型照常推理到底座型号关停 | `scan` 会把 `/v1/fine_tuning`、`client.fine_tuning.jobs.create`、`openai.fineTuning.jobs.create` 报出来 |
| 代码里搜不到型号名，却照样 404 | 型号写在 `.env`、YAML、`docker-compose`、`.ipynb` 里，或者是 OpenRouter 写法 `openai/gpt-5-mini`、微调名 `ft:gpt-…` | `scan` 默认就扫这些配置文件和写法；依赖库自带的默认型号要看库的文档 |
| Gemini 接口不报错，但回答变了、账单变了，响应里的 `modelVersion` 和你请求的型号对不上 | 2026-12-01 起发给 gemini-2.5-pro 的请求被自动转给 gemini-3.8-flash，按新模型计费 | `python sunset_check.py list --within 45` 看哪些型号在被转发 |
| 百炼、腾讯云开发、火山方舟的型号调用开始失败 | 见上表：2026-12-30、2027-01-19、2027-01-22、2027-03-01 几批 | 同上；`text-embedding-v1/v2` 换型号后要重新生成全部向量 |
| 同样写的 `gpt-5-mini`，走 Azure 或 OpenRouter 的项目 12-11 后照常能用，扫出来却说“已关停” | Azure OpenAI 的退役日和 OpenAI 直连不同：gpt-5、gpt-5-nano 到 2027-02-09，gpt-5-mini 到 2027-07-13，gpt-5-pro 到 2027-04-07；o3、o3-pro、o4-mini 在 Azure 上 2026-11-19 就停了，比直连还早。OpenRouter 上 gpt-5、gpt-5-mini、gpt-5-nano 2026-12-12 仍能调（只剩 Azure 一家供应），o3、o3-pro、gpt-5-pro 已下架 | `scan` 检测到 `AzureOpenAI(`、`azure_endpoint`、`.openai.azure.com`、`AZURE_OPENAI_` 会补一句 Azure 退役日；检测到 `openrouter.ai` 或 `openai/` 写法会提示去看 openrouter.ai/api/v1/models 的 `expiration_date` |

## 快速开始

```bash
python sunset_check.py list --within 45          # 前后 45 天内关停或被转发的型号
python sunset_check.py scan ./你的项目            # 扫代码和配置
python sunset_check.py cost examples/usage.csv    # 估算换型号前后的账单
python sunset_check.py regress examples/samples.jsonl --old gpt-5-mini --new gpt-6.1-terra --out regress_out
```

用自带的例子跑一遍 `scan examples/demo_project`，输出大致是这样：

```
扫描了 2 个文件，找到 5 处。

按型号汇总（越急越靠前）：
  gemini-2.5-pro               被转发  已被转发 2 天（2026-12-01），1 处；官方推荐换成 gemini-3.8-flash（...）
  gpt-5-mini                   将关停  还剩 8 天（2026-12-11），1 处；官方推荐换成 gpt-6.1-terra
  o3                           将关停  还剩 8 天（2026-12-11），1 处；官方推荐换成 gpt-6.2-sol
  gpt-4o-mini                  待核   还剩 42 天（2027-01-14），1 处；官方推荐换成 gpt-6-luna
...
```

全局参数放在子命令前面：`--today 2026-12-03` 指定按哪天算剩余天数（默认今天），`--table`、`--prices` 换成你自己的表。

## scan：扫代码

```bash
python sunset_check.py scan ./项目A ./项目B --format text|json|csv
python sunset_check.py scan . --fail-within 14     # 有 14 天内关停或已关停的型号就返回退出码 1，可以放进 CI
python sunset_check.py scan . --include-docs       # 连 .md/.txt 文档一起扫
python sunset_check.py scan . --exclude legacy     # 跳过某个目录，可以给多次
```

- 扫的文件：常见代码文件、`.json/.yaml/.toml/.ini/.env` 这类配置、`Dockerfile`、`.ipynb`。默认跳过 `node_modules`、`.git`、虚拟环境、`dist/build` 等目录，单个文件超过 2MB 不扫。文件按 UTF-8 读，读不了再按 GBK 读。
- 匹配规则是整词匹配：`gpt-5` 不会误中 `gpt-5.1` 或 `gpt-5-mini`；`openai/gpt-5-mini`（OpenRouter 写法）和 `ft:gpt-4o-mini-2024-07-18:org::id`（微调模型）都能认出底座型号。表里没有的带日期快照（比如 `gpt-5-mini-2025-09-30`）会按不带日期的名字处理。
- `o1`、`o3` 这种很短的名字在注释、正文里也常出现，所以只在像配置值的地方才算：引号里、`=` 后面、`:` 后面、`/` 后面。
- 输出里每处都带一行上下文。`sk-...` 这类密钥会被打码成 `sk-***`，可以放心贴到群里或工单里。

## cost：估算账单

调用日志是 CSV，至少三列：模型、输入 token、输出 token；可选第四列缓存命中的输入 token。下面这些列名都认：

| 含义 | 可用列名 |
|---|---|
| 模型 | `model` `模型` `model_name` `engine` |
| 输入 token | `input_tokens` `prompt_tokens` `input` `输入` |
| 输出 token | `output_tokens` `completion_tokens` `output` `输出` |
| 缓存命中 token（可选） | `cached_input_tokens` `cached_tokens` `cache_read_tokens` `缓存` |

输入 token 指总输入，缓存命中的那部分也算在内。工具先按模型汇总，再分别用旧型号和替代型号的单价各算一遍：

```bash
python sunset_check.py cost usage.csv
python sunset_check.py cost usage.csv --map gpt-5-mini=gpt-6-luna   # 不用官方推荐，自己指定替代型号
python sunset_check.py cost usage.csv --output-factor 1.3           # 假设新型号话更多，输出 token 多 30%
python sunset_check.py cost usage.csv --price-date 2027-01-01       # 按某天的单价算（有的型号到期调价）
python sunset_check.py cost usage.csv --format csv > 账单对比.csv
```

以自带例子为准（单价是 2026-12-03 从官方价格页核对的）：gpt-5-mini 每百万 token 输入 0.25 美元、输出 2 美元；官方推荐的 gpt-6.1-terra 输入 1 美元、输出 5 美元。同样的用量，换过去账单大约是原来的 3 倍。如果业务只是做分类、抽取这类简单任务，可以用 `--map` 试试更便宜的 gpt-6-luna（输入 0.1 美元、输出 0.5 美元），不过换之前一定要先跑回归对比。

## regress：回归对比清单

```bash
python sunset_check.py regress 样本.jsonl --old gpt-5-mini --new gpt-6.1-terra --out regress_out
```

样本支持三种格式：

- `.jsonl`：每行一个对象，取 `input`、`prompt` 或 `messages` 字段，可选 `id`、`expected`
- `.csv`：取 `input` 或 `prompt` 列，可选 `id`、`expected` 列
- 其他文本：每行一条

生成三个文件：

- `tasks.jsonl`：每条样本用新旧两个型号各跑一次，共 2N 个调用任务。用你自己的脚本或客户端去跑，费用记在你自己的账号或中转站上。
- `results_template.csv`：把两边的输出填进去，`verdict` 一列填 `一样 / 新的更好 / 新的更差 / 新的不能用` 之一。
- `CHECKLIST.md`：跑之前要固定哪些参数、逐条要看什么、什么情况下先别切换。

填完后运行 `python sunset_check.py regress-summary regress_out/results_template.csv` 出汇总。“新的更差”加上“新的不能用”超过 5% 时，会提示先别切换。

## 数据来源和核对日期

| 内容 | 来源 | 核对日期 |
|---|---|---|
| OpenAI 型号关停日和推荐替代型号 | https://developers.openai.com/api/docs/deprecations | 2026-12-03 |
| OpenAI 单价（标准档，≤272K 输入） | https://developers.openai.com/api/docs/pricing | 2026-12-03 |
| Gemini 转发和弃用 | https://aistudio.google.com/docs/changelog | 2026-12-03 |
| Gemini 单价（付费档，≤200K） | https://aistudio.google.com/docs/pricing | 2026-12-03 |
| Azure OpenAI 退役日（`other_channels`） | https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule | 2026-12-12 |

表里每一条都写了自己的 `source` 和 `checked`。更新时直接改 JSON，改完跑一遍测试，测试会检查每条是否都有来源链接和核对日期、日期能不能解析、型号名有没有重复。

价格表的写法：

```json
"gemini-3.8-flash": [
  {"input": 0.75, "cached_input": null, "output": 3.75, "valid_to": "2026-12-31", "source": "...", "checked": "2026-12-03"},
  {"input": 1.5,  "cached_input": null, "output": 7.5,  "valid_from": "2027-01-01", "source": "...", "checked": "2026-12-03"}
]
```

`cached_input` 为 null 时，缓存命中的部分按普通输入价计算。

## 局限

- **只收官方页面上的数据。** 中转站的下线时间可能比官方早，也可能晚，有的会悄悄把旧型号名映射到别的模型上，要以中转站自己的公告为准。中转站单价各家不一样，可以用 `--prices` 换成你自己的价目表。
- **不带日期的别名没有定论。** OpenAI 2027-01-14 那一批只列了带日期的快照（如 `gpt-4o-2024-08-06`），没有单列 `gpt-4o`、`gpt-4o-mini`、`gpt-4.1`、`gpt-4.1-mini` 这几个别名。工具把它们标成“待核”，按同一天预警。`gpt-4.1-nano` 已于 2026-10-23 关停（OpenAI 直连）。
- **Azure 上这批晚三个月。** gpt-4o 2024-08-06/2024-11-20、gpt-4o-mini 2024-07-18、gpt-4.1、gpt-4.1-mini（2025-04-14）在 Azure 上到 2027-04-14 才退役，gpt-4o 2024-05-13 是 2027-01-14，gpt-4.1-nano 也到 2027-04-14；Global/Data Zone Standard 部署到期自动升级 gpt-5.1，Provisioned 部署不自动升级，要自己建新部署。微软会改日期（gpt-5-mini 11 月初写的是 2027-02-09，后来推到 2027-07-13），以 Azure 门户为准。
- **gemini-2.5-pro、gemini-2.5-flash 的单价没写。** 官方价格页已经不再列出这两个型号，所以账单里它们的“现在”一栏显示“待核”。它们从 12-01 起已经按新型号计费，“换后”那一栏才是你现在实际付的钱。
- **gpt-5-pro、o3-pro 的替代方案是 gpt-6.2-sol 的 pro 推理模式，** 官方价格表没有单列这个模式的价格，所以新账单标“待核”。
- **扫不出拼出来的型号名。** 比如 `f"gpt-{ver}"`，或者从数据库、远程配置中心读出来的型号名。部署环境的环境变量也要自己去查。
- **账单只是粗估。** 新旧型号的分词方式不同，同一段文字算出来的 token 数会有差别；推理模型的思考 token 也算在输出里，新型号话多话少要靠回归测试实测，再用 `--output-factor` 修正。批处理价、长上下文价、优先档价格都没有计入。
- 弃用表会过期。每次用之前先看一眼 `list` 输出第一行的核对日期，关停日前后最好重新核对一遍官方页面。

## 测试

```bash
python -m unittest test_sunset_check -v
```

共 24 项测试，覆盖数据表格式、整词匹配和短名字的误报、密钥打码、目录跳过、GBK 文件、单价按日期生效、“待核”的各种情况、手动指定替代型号、三种样本格式和结果汇总。测试不联网，也不调用任何接口。

## 许可

MIT

## 作者

格里灰丝 · [myagilab.com](https://myagilab.com)：做 AI 落地和业务自动化。有问题欢迎提 Issue。
