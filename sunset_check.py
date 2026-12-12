#!/usr/bin/env python3
"""model-sunset-check: 找出代码里快要关停的大模型型号，估算换型号前后的账单，生成回归对比清单。

只用 Python 标准库，不联网，不调用任何模型接口。

    python sunset_check.py list                      # 看弃用表和剩余天数
    python sunset_check.py scan 你的项目目录          # 扫代码和配置
    python sunset_check.py cost 调用日志.csv          # 估算换型号前后的账单
    python sunset_check.py regress 样本.jsonl --old gpt-5-mini --new gpt-6.1-terra --out 回归目录
    python sunset_check.py regress-summary 回归目录/results_template.csv
"""
import argparse
import csv
import datetime as dt
import io
import json
import os
import re
import sys

__version__ = "0.1.0"

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_TABLE = os.path.join(HERE, "data", "sunset_table.json")
DEFAULT_PRICES = os.path.join(HERE, "data", "prices.json")

PENDING = "待核"

STATUS_LABEL = {
    "deprecated": "将关停",
    "shutdown": "已关停",
    "rerouted": "被转发",
    "watch": "待核",
}

CODE_EXTS = {
    ".py", ".ipynb", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte",
    ".go", ".java", ".kt", ".kts", ".scala", ".rb", ".php", ".cs", ".rs", ".swift",
    ".c", ".cc", ".cpp", ".h", ".hpp", ".lua", ".dart", ".r", ".sql", ".sh", ".bash",
    ".zsh", ".ps1", ".bat", ".cmd", ".json", ".jsonc", ".yaml", ".yml", ".toml", ".ini",
    ".cfg", ".conf", ".env", ".properties", ".tf", ".hcl", ".xml", ".gradle", ".html",
}
DOC_EXTS = {".md", ".txt", ".rst", ".adoc"}
EXTRA_FILENAMES = {"dockerfile", "makefile", "procfile", ".env"}
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "env",
    ".tox", ".mypy_cache", ".pytest_cache", "dist", "build", ".next", ".nuxt",
    "site-packages", ".idea", ".vscode", "target", "vendor", ".gradle",
}
MAX_FILE_BYTES = 2 * 1024 * 1024

# 模型名由字母、数字、点、横杠、下划线组成；冒号和斜杠当分隔符，
# 这样 "openai/gpt-5"、"ft:gpt-4o-mini-2024-07-18:org::abc" 都能拆出模型名。
TOKEN_RE = re.compile(r"(?<![A-Za-z0-9._-])[A-Za-z0-9][A-Za-z0-9._-]*")
SECRET_RE = re.compile(r"(sk-|AIza|ghp_|xox[bap]-)[A-Za-z0-9_\-]{8,}")
DATE_SUFFIX_RE = re.compile(r"-\d{4}-\d{2}-\d{2}$")


# ---------------------------------------------------------------- 数据
def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def parse_date(s):
    return dt.datetime.strptime(s, "%Y-%m-%d").date()


def today_arg(s):
    return parse_date(s) if s else dt.date.today()


class Table:
    """弃用表：按小写模型名查条目。"""

    def __init__(self, data):
        self.meta = data.get("meta", {})
        self.entries = data["entries"]
        self.by_name = {}
        for e in self.entries:
            for n in e["names"]:
                self.by_name[n.lower()] = e

    @classmethod
    def load(cls, path=None):
        return cls(load_json(path or DEFAULT_TABLE))

    def lookup(self, name):
        """先精确匹配；表里没有的带日期快照（如 gpt-5-mini-2025-09-01）退回不带日期的名字。"""
        low = name.lower()
        e = self.by_name.get(low)
        if e:
            return e
        e = self.by_name.get(DATE_SUFFIX_RE.sub("", low))
        # exact_only：阿里云百炼等厂商按快照逐个列下线名单，没列的新快照不能退回别名去报
        return None if (e and e.get("exact_only")) else e


def is_ambiguous(name, entry):
    """o1、o3 这种短名字在普通文字里也会出现，只在像配置值的位置才算。"""
    return len(name) <= 3 or bool(entry.get("ambiguous"))


def days_left(entry, today):
    return (parse_date(entry["shutdown_date"]) - today).days


def describe_days(entry, today):
    d = days_left(entry, today)
    st = entry["status"]
    if st == "rerouted":
        return ("已被转发 %d 天" % -d) if d < 0 else ("今天开始转发" if d == 0 else "%d 天后开始转发" % d)
    if d < 0:
        return "已关停 %d 天" % -d
    if d == 0:
        return "今天关停"
    return "还剩 %d 天" % d


def replacement_text(entry):
    parts = []
    for r in entry.get("replacements", []):
        t = r["model"]
        if r.get("note"):
            t += "（%s）" % r["note"]
        parts.append(t)
    return " 或 ".join(parts) if parts else "官方未给"


# ---------------------------------------------------------------- 扫描
def wanted_file(name, include_docs):
    low = name.lower()
    if low in EXTRA_FILENAMES or low.startswith(".env"):
        return True
    ext = os.path.splitext(low)[1]
    if ext in CODE_EXTS:
        return True
    return include_docs and ext in DOC_EXTS


def iter_files(root, include_docs=False, exclude=()):
    if os.path.isfile(root):
        yield root
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and d not in exclude)
        for fn in sorted(filenames):
            if fn in exclude or not wanted_file(fn, include_docs):
                continue
            yield os.path.join(dirpath, fn)


def read_text(path):
    try:
        if os.path.getsize(path) > MAX_FILE_BYTES:
            return None
        with open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return None
    if b"\x00" in raw[:4096]:
        return None
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def value_like(line, start, end):
    """名字前面紧挨着引号、=、:、/ 之一（跳过空格），或后面紧挨着引号，就当成配置值。"""
    i = start - 1
    while i >= 0 and line[i] in " \t":
        i -= 1
    before = line[i] if i >= 0 else ""
    after = line[end] if end < len(line) else ""
    return (before != "" and before in "\"'`=:/") or (after != "" and after in "\"'`")


def clean_context(line, limit=160):
    s = SECRET_RE.sub(lambda m: m.group(1) + "***", line.strip())
    return s if len(s) <= limit else s[: limit - 3] + "..."


AZURE_RE = re.compile(r"AzureOpenAI\(|azure_endpoint|\.openai\.azure\.com|AZURE_OPENAI_")
OPENROUTER_RE = re.compile(r"openrouter\.ai|[\"'`]openai/")


def channel_flags(text):
    """整个文件里有没有 Azure OpenAI / OpenRouter 的写法。"""
    return {"azure": bool(AZURE_RE.search(text)), "openrouter": bool(OPENROUTER_RE.search(text))}


def azure_retire(entry):
    for c in entry.get("other_channels", []):
        if c.get("channel") == "azure":
            return c
    return None


def channel_notes(entry, flags):
    """按文件里的写法补一句通道提示（只对 OpenAI 型号）。"""
    notes = []
    if entry.get("provider") != "openai":
        return notes
    az = azure_retire(entry)
    if flags.get("azure") and az:
        t = "检测到 Azure 写法：Azure 退役日 %s，以 Azure 门户为准" % az["retire"]
        if az.get("note"):
            t += "（%s）" % az["note"]
        notes.append(t)
    if flags.get("openrouter"):
        notes.append("OpenRouter 可能改走 Azure 通道继续供应，以 openrouter.ai/api/v1/models 的 expiration_date 为准")
    return notes


def scan_text(text, table, path="<text>"):
    hits = []
    flags = channel_flags(text)
    for lineno, line in enumerate(text.splitlines(), 1):
        for m in TOKEN_RE.finditer(line):
            tok = m.group(0).rstrip(".-_")
            entry = table.lookup(tok)
            if not entry:
                continue
            end = m.start() + len(tok)
            if is_ambiguous(tok, entry) and not value_like(line, m.start(), end):
                continue
            hits.append({"file": path, "line": lineno, "model": tok, "entry": entry,
                         "context": clean_context(line), "channel_notes": channel_notes(entry, flags)})
    return hits


def scan_paths(paths, table, include_docs=False, exclude=()):
    hits, nfiles = [], 0
    for root in paths:
        for fp in iter_files(root, include_docs, exclude):
            text = read_text(fp)
            if text is None:
                continue
            nfiles += 1
            hits.extend(scan_text(text, table, fp))
    return hits, nfiles


def hit_row(h, today):
    e = h["entry"]
    return {
        "file": h["file"], "line": h["line"], "model": h["model"],
        "provider": e["provider"], "status": e["status"],
        "status_label": STATUS_LABEL.get(e["status"], e["status"]),
        "shutdown_date": e["shutdown_date"], "days_left": days_left(e, today),
        "when": describe_days(e, today), "replacement": replacement_text(e),
        "note": e.get("note", ""), "source": e["source"], "checked": e["checked"],
        "context": h["context"], "other_channels": e.get("other_channels", []),
        "channel_notes": h.get("channel_notes", []),
    }


def render_scan(rows, nfiles, fmt):
    if fmt == "json":
        return json.dumps({"files_scanned": nfiles, "hits": rows}, ensure_ascii=False, indent=1)
    if fmt == "csv":
        buf = io.StringIO()
        cols = ["file", "line", "model", "status_label", "shutdown_date", "days_left", "replacement", "note", "source", "context", "channel_notes"]
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(dict(r, channel_notes="；".join(r.get("channel_notes", []))))
        return buf.getvalue()
    out = ["扫描了 %d 个文件，找到 %d 处。" % (nfiles, len(rows))]
    if not rows:
        return out[0]
    models = {}
    for r in rows:
        models.setdefault(r["model"], []).append(r)
    out.append("")
    out.append("按型号汇总（越急越靠前）：")
    for name, rs in sorted(models.items(), key=lambda kv: (kv[1][0]["days_left"], kv[0])):
        r = rs[0]
        out.append("  %-28s %-4s %s（%s），%d 处；官方推荐换成 %s" % (
            name, r["status_label"], r["when"], r["shutdown_date"], len(rs), r["replacement"]))
        if r["note"]:
            out.append("  %-28s 注：%s" % ("", r["note"]))
        cn = []
        for x in rs:
            for t in x.get("channel_notes", []):
                if t not in cn:
                    cn.append(t)
        for t in cn:
            out.append("  %-28s 注：%s" % ("", t))
    out.append("")
    out.append("明细：")
    for r in rows:
        out.append("  %s:%d  %s  ->  %s" % (r["file"], r["line"], r["model"], r["context"]))
        for t in r.get("channel_notes", []):
            out.append("      %s" % t)
    return "\n".join(out)


# ---------------------------------------------------------------- 账单
HEADER_ALIASES = {
    "model": {"model", "模型", "model_name", "engine"},
    "input": {"input_tokens", "prompt_tokens", "input", "输入", "输入token", "输入tokens"},
    "output": {"output_tokens", "completion_tokens", "output", "输出", "输出token", "输出tokens"},
    "cached": {"cached_input_tokens", "cached_tokens", "cache_read_tokens", "缓存", "缓存token"},
}


def _norm_header(h):
    return (h or "").strip().lower().replace(" ", "_").lstrip("﻿")


def read_usage(path):
    """读调用日志 CSV，按模型汇总 token。返回 {model: {input, output, cached, calls}}。"""
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        colmap = {}
        for h in reader.fieldnames or []:
            nh = _norm_header(h)
            for key, names in HEADER_ALIASES.items():
                if nh in names and key not in colmap:
                    colmap[key] = h
        for need in ("model", "input", "output"):
            if need not in colmap:
                raise ValueError("调用日志缺少列：%s（可用列名：%s）" % (need, "/".join(sorted(HEADER_ALIASES[need]))))
        agg = {}
        for row in reader:
            m = (row.get(colmap["model"]) or "").strip()
            if not m:
                continue
            a = agg.setdefault(m, {"input": 0, "output": 0, "cached": 0, "calls": 0})
            a["input"] += _int(row.get(colmap["input"]))
            a["output"] += _int(row.get(colmap["output"]))
            if "cached" in colmap:
                a["cached"] += _int(row.get(colmap["cached"]))
            a["calls"] += 1
        return agg


def _int(v):
    v = (v or "").strip().replace(",", "")
    if not v:
        return 0
    return int(float(v))


class Prices:
    def __init__(self, data):
        self.meta = data.get("meta", {})
        self.models = {k.lower(): v for k, v in data.get("models", {}).items()}

    @classmethod
    def load(cls, path=None):
        return cls(load_json(path or DEFAULT_PRICES))

    def get(self, model, on):
        """按日期取单价；带日期的快照名查不到时退回不带日期的名字。查不到返回 None。"""
        for name in (model.lower(), DATE_SUFFIX_RE.sub("", model.lower())):
            for p in self.models.get(name, []):
                if p.get("valid_from") and on < parse_date(p["valid_from"]):
                    continue
                if p.get("valid_to") and on > parse_date(p["valid_to"]):
                    continue
                return p
        return None


def bill(usage, price):
    """usage 的 input 是总输入（含缓存命中部分）。没有缓存价的按普通输入价算。"""
    if price is None:
        return None
    cached = min(usage["cached"], usage["input"])
    fresh = usage["input"] - cached
    cprice = price.get("cached_input")
    if cprice is None:
        cprice = price["input"]
    return (fresh * price["input"] + cached * cprice + usage["output"] * price["output"]) / 1e6


def pick_target(model, table, mapping):
    if model.lower() in mapping:
        return mapping[model.lower()], "手动指定", False
    e = table.lookup(model)
    if not e or not e.get("replacements"):
        return None, "不在弃用表里", False
    r = e["replacements"][0]
    uncertain = "reasoning.mode" in r.get("note", "")
    note = "官方推荐" + ("：%s" % r["note"] if r.get("note") else "")
    return r["model"], note, uncertain


def estimate(agg, table, prices, on, mapping=None, output_factor=1.0):
    mapping = {k.lower(): v for k, v in (mapping or {}).items()}
    rows = []
    for model in sorted(agg):
        u = agg[model]
        target, how, uncertain = pick_target(model, table, mapping)
        old_p = prices.get(model, on)
        new_u = dict(u, output=int(round(u["output"] * output_factor)))
        new_p = prices.get(target, on) if target else None
        old_cost = bill(u, old_p)
        new_cost = bill(new_u, new_p) if target else old_cost
        if uncertain:
            new_cost = None
        flags = []
        if old_p is None:
            flags.append("原型号单价%s" % PENDING)
        if target and (new_p is None or uncertain):
            flags.append("新型号单价%s" % PENDING)
        e = table.lookup(model)
        if e and e["status"] == "rerouted" and days_left(e, on) <= 0:
            flags.append("厂商已经在按新型号回答和计费，“换后”就是你现在实际付的钱")
        rows.append({
            "model": model, "calls": u["calls"], "input_tokens": u["input"],
            "cached_input_tokens": u["cached"], "output_tokens": u["output"],
            "status": STATUS_LABEL.get(e["status"], e["status"]) if e else "正常",
            "target": target or "（不用换）", "target_how": how,
            "old_cost": old_cost, "new_cost": new_cost,
            "ratio": (new_cost / old_cost) if (old_cost and new_cost is not None) else None,
            "flags": flags,
            "price_sources": sorted({p["source"] for p in (old_p, new_p) if p}),
        })
    return rows


def _money(v):
    return PENDING if v is None else "$%.4f" % v


def render_cost(rows, on, output_factor, fmt):
    if fmt == "json":
        return json.dumps({"price_date": on.isoformat(), "output_factor": output_factor, "rows": rows},
                          ensure_ascii=False, indent=1)
    if fmt == "csv":
        buf = io.StringIO()
        cols = ["model", "status", "calls", "input_tokens", "cached_input_tokens", "output_tokens",
                "target", "target_how", "old_cost", "new_cost", "ratio", "flags"]
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            r2 = dict(r)
            r2["old_cost"] = "" if r["old_cost"] is None else round(r["old_cost"], 6)
            r2["new_cost"] = "" if r["new_cost"] is None else round(r["new_cost"], 6)
            r2["ratio"] = "" if r["ratio"] is None else round(r["ratio"], 3)
            r2["flags"] = "；".join(r["flags"])
            w.writerow(r2)
        return buf.getvalue()
    out = ["按 %s 的官方标准单价估算（美元）。新型号输出 token 按原来的 %.2f 倍算。" % (on.isoformat(), output_factor), ""]
    tot_old = tot_new = 0.0
    complete = True
    for r in rows:
        ratio = "" if r["ratio"] is None else "，约为原来的 %.2f 倍" % r["ratio"]
        out.append("  %-24s %-4s %d 次调用，输入 %d / 输出 %d token" % (
            r["model"], r["status"], r["calls"], r["input_tokens"], r["output_tokens"]))
        if r["target_how"] == "不在弃用表里":
            out.append("  %-24s 不在弃用表里，不用换；按现价 %s" % ("", _money(r["old_cost"])))
        else:
            out.append("  %-24s 现在 %s  ->  换成 %s 后 %s%s" % (
                "", _money(r["old_cost"]), r["target"], _money(r["new_cost"]), ratio))
            out.append("  %-24s （%s）" % ("", r["target_how"]))
        if r["flags"]:
            out.append("  %-24s 注意：%s" % ("", "；".join(r["flags"])))
        if r["old_cost"] is None or r["new_cost"] is None:
            complete = False
        else:
            tot_old += r["old_cost"]
            tot_new += r["new_cost"]
    out.append("")
    out.append("合计（只算单价齐全的行）：现在 $%.4f -> 换后 $%.4f%s" % (
        tot_old, tot_new, "" if complete else "；有标“待核”的行没算进合计"))
    return "\n".join(out)


# ---------------------------------------------------------------- 回归清单
VERDICTS = ["一样", "新的更好", "新的更差", "新的不能用"]
TEMPLATE_COLS = ["sample_id", "input_preview", "expected", "old_model", "old_output", "new_model",
                 "new_output", "verdict", "notes"]


def read_samples(path):
    """支持 .jsonl（input/prompt/messages 字段）、.csv（input 或 prompt 列）、其他文本（每行一条）。"""
    ext = os.path.splitext(path)[1].lower()
    samples = []
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        if ext == ".jsonl":
            for i, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if isinstance(obj, str):
                    obj = {"input": obj}
                inp = obj.get("input", obj.get("prompt", obj.get("messages")))
                if inp is None:
                    raise ValueError("第 %d 行没有 input / prompt / messages 字段" % i)
                samples.append({"id": str(obj.get("id", len(samples) + 1)), "input": inp,
                                "expected": obj.get("expected", "")})
        elif ext == ".csv":
            reader = csv.DictReader(f)
            cols = {_norm_header(h): h for h in reader.fieldnames or []}
            key = cols.get("input") or cols.get("prompt") or cols.get("输入")
            if not key:
                raise ValueError("样本 CSV 需要 input 或 prompt 列")
            for row in reader:
                if not (row.get(key) or "").strip():
                    continue
                sid = row.get(cols.get("id", ""), "") or str(len(samples) + 1)
                samples.append({"id": str(sid), "input": row[key],
                                "expected": row.get(cols.get("expected", ""), "") or ""})
        else:
            for line in f:
                if line.strip():
                    samples.append({"id": str(len(samples) + 1), "input": line.rstrip("\r\n"), "expected": ""})
    ids = [s["id"] for s in samples]
    if len(set(ids)) != len(ids):
        raise ValueError("样本 id 有重复")
    return samples


def _preview(inp, n=80):
    s = inp if isinstance(inp, str) else json.dumps(inp, ensure_ascii=False)
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 3] + "..."


def build_regress(samples, old, new, outdir, table=None, today=None):
    os.makedirs(outdir, exist_ok=True)
    tasks_path = os.path.join(outdir, "tasks.jsonl")
    with open(tasks_path, "w", encoding="utf-8", newline="\n") as f:
        for s in samples:
            for role, model in (("old", old), ("new", new)):
                f.write(json.dumps({"task_id": "%s-%s" % (s["id"], role), "sample_id": s["id"],
                                    "model": model, "input": s["input"]}, ensure_ascii=False) + "\n")
    tpl_path = os.path.join(outdir, "results_template.csv")
    with open(tpl_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=TEMPLATE_COLS)
        w.writeheader()
        for s in samples:
            w.writerow({"sample_id": s["id"], "input_preview": _preview(s["input"]), "expected": s["expected"],
                        "old_model": old, "old_output": "", "new_model": new, "new_output": "",
                        "verdict": "", "notes": ""})
    deadline = ""
    if table is not None:
        e = table.lookup(old)
        if e:
            deadline = "\n%s 的状态：%s，%s（%s，来源 %s，核对于 %s）。\n" % (
                old, STATUS_LABEL.get(e["status"], e["status"]), describe_days(e, today or dt.date.today()),
                e["shutdown_date"], e["source"], e["checked"])
    md = CHECKLIST_MD.format(old=old, new=new, n=len(samples), deadline=deadline, verdicts=" / ".join(VERDICTS))
    md_path = os.path.join(outdir, "CHECKLIST.md")
    with open(md_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(md)
    return {"tasks": tasks_path, "template": tpl_path, "checklist": md_path, "samples": len(samples)}


CHECKLIST_MD = """# 回归对比清单：{old} -> {new}
{deadline}
样本 {n} 条，每条要分别用两个模型跑一次，共 {n} x 2 次调用。本工具只生成清单，**不调用任何接口**，
调用费用由你自己的账号或中转站承担，跑之前先用 `cost` 子命令估一下钱。

## 文件

- `tasks.jsonl`：每行一个调用任务（task_id、sample_id、model、input），用你自己的脚本或现成客户端逐行调用。
- `results_template.csv`：把两边输出填进 old_output / new_output，verdict 填 {verdicts} 之一，notes 写原因。
- 填完运行 `python sunset_check.py regress-summary results_template.csv` 出汇总。

## 跑之前固定这些参数，两边保持一致

- [ ] temperature / top_p（能设 0 就设 0，不能设的模型在 notes 里写明）
- [ ] 系统提示词、工具定义、response_format / JSON schema
- [ ] 最大输出长度；推理模型的推理强度（reasoning effort）要写明
- [ ] 同一时间段跑，避免中转站在中间切换上游

## 逐条看什么

- [ ] 结构化输出：JSON 能不能解析、字段齐不齐、枚举值有没有变
- [ ] 结果对不对：有 expected 的对照 expected；分类、抽取类任务算准确率
- [ ] 拒答和截断：新模型有没有多出拒答、话说一半
- [ ] 长度和 token：输出 token 变多会直接抬高账单，记下两边的 usage
- [ ] 识图、语音类任务单独抽查，这类最容易变差
- [ ] 延迟：首字时间和总耗时

## 判定建议

- “新的更差”和“新的不能用”加起来超过 5% 的任务，先别切，换更大一档的替代模型再测一轮。
- 只差在格式上的，优先改提示词或加 JSON schema，再重测这几条。
- 关停日前至少留 2 天做切换和回滚准备；中转站有时比官方更早下线。
"""


def summarize_results(path):
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    counts = {v: 0 for v in VERDICTS}
    counts["未填"] = 0
    other = 0
    for r in rows:
        v = (r.get("verdict") or "").strip()
        if not v:
            counts["未填"] += 1
        elif v in counts:
            counts[v] += 1
        else:
            other += 1
    if other:
        counts["其他写法"] = other
    done = len(rows) - counts["未填"]
    bad = counts["新的更差"] + counts["新的不能用"]
    return {"total": len(rows), "filled": done, "counts": counts,
            "bad_rate": (bad / done) if done else None}


# ---------------------------------------------------------------- 命令行
def render_list(table, today, within=None, fmt="text"):
    rows = []
    for e in sorted(table.entries, key=lambda e: (e["shutdown_date"], e["names"][0])):
        d = days_left(e, today)
        if within is not None and (d > within or d < -within):
            continue
        rows.append({"names": e["names"], "provider": e["provider"], "status": e["status"],
                     "shutdown_date": e["shutdown_date"], "days_left": d, "when": describe_days(e, today),
                     "replacement": replacement_text(e), "note": e.get("note", ""),
                     "source": e["source"], "checked": e["checked"],
                     "other_channels": e.get("other_channels", [])})
    if fmt == "json":
        return json.dumps(rows, ensure_ascii=False, indent=1)
    out = ["弃用表核对日期：%s；今天按 %s 算。" % (table.meta.get("checked", "?"), today.isoformat()), ""]
    for r in rows:
        out.append("%s  %-4s %-14s %s" % (r["shutdown_date"], STATUS_LABEL.get(r["status"], r["status"]),
                                         r["when"], ", ".join(r["names"])))
        out.append("            -> %s%s" % (r["replacement"], ("；" + r["note"]) if r["note"] else ""))
        for c in r["other_channels"]:
            out.append("            Azure 退役日 %s%s" % (c["retire"], ("（%s）" % c["note"]) if c.get("note") else "")
                       if c.get("channel") == "azure" else "            %s：%s" % (c.get("channel"), c["retire"]))
    return "\n".join(out)


def parse_map(items):
    m = {}
    for it in items or []:
        if "=" not in it:
            raise SystemExit("--map 的格式是 旧型号=新型号，收到：%s" % it)
        a, b = it.split("=", 1)
        m[a.strip()] = b.strip()
    return m


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sunset_check", description="大模型型号关停检查（离线，只用标准库）")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--table", help="弃用表 JSON（默认用自带的 data/sunset_table.json）")
    ap.add_argument("--prices", help="单价表 JSON（默认用自带的 data/prices.json）")
    ap.add_argument("--today", help="按哪天算剩余天数，YYYY-MM-DD，默认今天")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("list", help="列出弃用表")
    p.add_argument("--within", type=int, help="只看前后 N 天内关停的")
    p.add_argument("--format", choices=["text", "json"], default="text")

    p = sub.add_parser("scan", help="扫描目录里的代码和配置")
    p.add_argument("paths", nargs="+")
    p.add_argument("--include-docs", action="store_true", help="也扫 .md/.txt/.rst 文档")
    p.add_argument("--exclude", action="append", default=[], help="跳过的目录或文件名，可多次给")
    p.add_argument("--format", choices=["text", "json", "csv"], default="text")
    p.add_argument("--fail-within", type=int, help="有 N 天内关停（或已关停）的型号就返回退出码 1，给 CI 用")

    p = sub.add_parser("cost", help="按调用日志估算换型号前后的账单")
    p.add_argument("usage_csv")
    p.add_argument("--map", action="append", help="手动指定替代型号：旧=新，可多次给")
    p.add_argument("--price-date", help="按哪天的单价算，默认同 --today")
    p.add_argument("--output-factor", type=float, default=1.0, help="假设新型号输出 token 是原来的几倍，默认 1")
    p.add_argument("--format", choices=["text", "json", "csv"], default="text")

    p = sub.add_parser("regress", help="生成回归对比任务清单和结果模板（不调用接口）")
    p.add_argument("samples")
    p.add_argument("--old", required=True)
    p.add_argument("--new", required=True)
    p.add_argument("--out", required=True)

    p = sub.add_parser("regress-summary", help="汇总填好的结果模板")
    p.add_argument("results_csv")

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 0
    today = today_arg(args.today)
    table = Table.load(args.table)

    if args.cmd == "list":
        print(render_list(table, today, args.within, args.format))
        return 0
    if args.cmd == "scan":
        hits, nfiles = scan_paths(args.paths, table, args.include_docs, set(args.exclude))
        rows = [hit_row(h, today) for h in hits]
        rows.sort(key=lambda r: (r["days_left"], r["file"], r["line"]))
        print(render_scan(rows, nfiles, args.format))
        if args.fail_within is not None and any(r["days_left"] <= args.fail_within for r in rows):
            return 1
        return 0
    if args.cmd == "cost":
        on = parse_date(args.price_date) if args.price_date else today
        rows = estimate(read_usage(args.usage_csv), table, Prices.load(args.prices), on,
                        parse_map(args.map), args.output_factor)
        print(render_cost(rows, on, args.output_factor, args.format))
        return 0
    if args.cmd == "regress":
        res = build_regress(read_samples(args.samples), args.old, args.new, args.out, table, today)
        print("已生成 %d 条样本的对比清单（%d 次调用，未调用任何接口）：" % (res["samples"], res["samples"] * 2))
        for k in ("tasks", "template", "checklist"):
            print("  " + res[k])
        return 0
    if args.cmd == "regress-summary":
        s = summarize_results(args.results_csv)
        print("共 %d 条，已填 %d 条。" % (s["total"], s["filled"]))
        for k, v in s["counts"].items():
            print("  %s：%d" % (k, v))
        if s["bad_rate"] is not None:
            print("新的更差或不能用：%.1f%%%s" % (s["bad_rate"] * 100, "，建议先别切" if s["bad_rate"] > 0.05 else ""))
        return 0
    return 2


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    sys.exit(main())
