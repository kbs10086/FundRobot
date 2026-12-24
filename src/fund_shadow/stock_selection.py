from __future__ import annotations

import re
from datetime import date
from typing import Any

from fund_shadow.schemas import ParsedIntent, ScreeningCondition, Snapshot, StockSelectionPlan


# 参考基金：要求“参考/模仿…基金…代码”或“参考…代码”，避免“参考沪深300，买入600000”
# 把普通股票代码误识别为基金代码。
_FUND_CODE_PATTERNS = (
    re.compile(
        r"(?:模仿|参考|复制|跟踪|对照)[^。；;，,\d]{0,12}?(?:基金|ETF|etf)"
        r"[^。；;，,\d]{0,4}?(\d{6})"
    ),
    re.compile(r"(?:模仿|参考|复制|跟踪|对照)\s*[:：]?\s*(\d{6})"),
    re.compile(r"(?:基金代码|基金)\s*[:：]?\s*(\d{6})"),
    re.compile(r"(?<!\d)(\d{6})(?!\d)\s*(?:基金|ETF|etf)"),
)
_NEGATED_REFERENCE = re.compile(
    r"(?:不模仿|不要模仿|不想模仿|不参考|不要参考|不想参考|无需参考|无参考基金|"
    r"不用参考|无需模仿|不复制|不要复制|不跟踪|不要跟踪|不对照)"
)
_DATE_PATTERN = re.compile(r"(20\d{2})[-年/](\d{1,2})[-月/](\d{1,2})日?")
_CODE_PATTERN = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_KNOWN_INDEX_CODES = frozenset(
    {"000300", "000905", "000852", "000016", "399006", "000688", "399300"}
)
_CAPITAL_PATTERN = re.compile(
    r"(?:可用资金|预算|资金|本金|投入|投资金额|金额)"
    r"[^0-9]{0,8}(\d+(?:\.\d+)?)\s*(亿|万)?\s*(?:元|块|人民币)?"
)
_GENERIC_CAPITAL_PATTERN = re.compile(
    r"(\d+(?:\.\d+)?)\s*(亿|万)\s*(?:元|块|人民币)?"
)
_HOLDING_PATTERN = re.compile(
    r"(?:最多|不超过|不高于|持有|选|一般|控制在|限制在)\s*(?:持有|选|为|是)?\s*(\d{1,2})\s*只"
)
_WEIGHT_CAP_PATTERN = re.compile(
    r"(?:单票|单只|单一|个股|每只)[^。；;，,]{0,10}?"
    r"(?:不超过|不高于|不超|上限|最大|≤|<=|最多|控制在|限制在)\s*(?:为|是|在)?\s*"
    r"(\d+(?:\.\d+)?)\s*%"
)
# 支持“波动不超过15%”“波动率0.15以内”“波动率不超过0.15”。
_VOLATILITY_PATTERN = re.compile(
    r"(?:年化)?波动(?:率)?[^。；;，,]{0,10}?(?:"
    r"(?:不超过|不高于|≤|<=|<|低于|小于|控制在)\s*(?:(\d+(?:\.\d+)?)\s*%|(0?\.\d+))"
    r"|(\d+(?:\.\d+)?)\s*%\s*(?:以内|以下)"
    r")"
)
_DRAWDOWN_PATTERN = re.compile(
    r"(?:最大)?回撤[^。；;，,]{0,10}?(?:"
    r"(?:不超过|不高于|≤|<=|<|低于|小于|控制在)\s*(?:(\d+(?:\.\d+)?)\s*%|(0?\.\d+))"
    r"|(\d+(?:\.\d+)?)\s*%\s*(?:以内|以下)"
    r")"
)
_ST_EXCLUSION_PATTERN = re.compile(
    r"(?:排除|剔除|不要|不买|回避|避开|去掉|去除|不选|不碰|不含)\s*\*?\s*st"
)

# 证监会门类及其常见别名。别名会映射到门类；无法精确映射的主题保留在
# `_AMBIGUOUS_SCOPE_KEYWORDS` 中，只作为风格说明和 ask 依据。
_INDUSTRY_ALIASES: dict[str, str] = {
    # A 农、林、牧、渔业
    "农、林、牧、渔业": "农、林、牧、渔业",
    "农林牧渔业": "农、林、牧、渔业",
    "农林牧渔": "农、林、牧、渔业",
    # B 采矿业
    "采矿业": "采矿业",
    # C 制造业
    "制造业": "制造业",
    # D 电力、热力、燃气及水生产和供应业
    "电力、热力、燃气及水生产和供应业": "电力、热力、燃气及水生产和供应业",
    "电力": "电力、热力、燃气及水生产和供应业",
    "公用事业": "电力、热力、燃气及水生产和供应业",
    # E 建筑业
    "建筑业": "建筑业",
    # F 批发和零售业
    "批发和零售业": "批发和零售业",
    "批发零售": "批发和零售业",
    "零售": "批发和零售业",
    # G 交通运输、仓储和邮政业
    "交通运输、仓储和邮政业": "交通运输、仓储和邮政业",
    "交通运输": "交通运输、仓储和邮政业",
    "物流": "交通运输、仓储和邮政业",
    # H 住宿和餐饮业
    "住宿和餐饮业": "住宿和餐饮业",
    "住宿餐饮": "住宿和餐饮业",
    "餐饮": "住宿和餐饮业",
    "住宿": "住宿和餐饮业",
    # I 信息传输、软件和信息技术服务业
    "信息传输、软件和信息技术服务业": "信息传输、软件和信息技术服务业",
    "信息技术": "信息传输、软件和信息技术服务业",
    "软件": "信息传输、软件和信息技术服务业",
    "互联网": "信息传输、软件和信息技术服务业",
    "通信": "信息传输、软件和信息技术服务业",
    # J 金融业
    "金融业": "金融业",
    "银行业": "金融业",
    "银行": "金融业",
    "金融": "金融业",
    "保险": "金融业",
    "证券": "金融业",
    "券商": "金融业",
    # K 房地产业
    "房地产业": "房地产业",
    "房地产": "房地产业",
    "地产": "房地产业",
    # L 租赁和商务服务业
    "租赁和商务服务业": "租赁和商务服务业",
    "租赁商务": "租赁和商务服务业",
    "租赁": "租赁和商务服务业",
    "商务服务": "租赁和商务服务业",
    # M 科学研究和技术服务业
    "科学研究和技术服务业": "科学研究和技术服务业",
    "科学研究": "科学研究和技术服务业",
    "科研服务": "科学研究和技术服务业",
    "技术服务": "科学研究和技术服务业",
    # N 水利、环境和公共设施管理业
    "水利、环境和公共设施管理业": "水利、环境和公共设施管理业",
    "水利": "水利、环境和公共设施管理业",
    "环保": "水利、环境和公共设施管理业",
    "公共设施": "水利、环境和公共设施管理业",
    # O 居民服务、修理和其他服务业
    "居民服务、修理和其他服务业": "居民服务、修理和其他服务业",
    "居民服务": "居民服务、修理和其他服务业",
    # P 教育
    "教育": "教育",
    # Q 卫生和社会工作
    "卫生和社会工作": "卫生和社会工作",
    "卫生": "卫生和社会工作",
    "社会工作": "卫生和社会工作",
    # R 文化、体育和娱乐业
    "文化、体育和娱乐业": "文化、体育和娱乐业",
    "文化体育": "文化、体育和娱乐业",
    "文化传媒": "文化、体育和娱乐业",
    "传媒": "文化、体育和娱乐业",
    "娱乐": "文化、体育和娱乐业",
    # S 综合
    "综合行业": "综合",
    "综合类": "综合",
}
_KNOWN_SECTORS = frozenset(_INDUSTRY_ALIASES.values())

# 跨越多个门类或需要更细行业/成分股数据的主题与风格词。不得强行映射为单一门类。
_AMBIGUOUS_SCOPE_KEYWORDS = (
    "消费",
    "科技",
    "医药",
    "医疗",
    "新能源",
    "新能源车",
    "半导体",
    "芯片",
    "军工",
    "红利",
    "高股息",
    "白酒",
    "食品饮料",
    "家电",
    "汽车",
    "光伏",
    "储能",
    "人工智能",
    "机器人",
    "创新药",
    "医疗器械",
    "云计算",
    "大数据",
)

# 否定与正向触发词。用于区分“不要银行”和“投资银行”，避免把排除项并入筛选。
_NEGATION_RE = re.compile(
    r"(?:不买|不要|不投|不选|不配置|不碰|不参与|不含|不纳入|不考虑|不想要|不看好|看空|"
    r"排除|剔除|回避|避开|去掉|去除|不作|不做|别买|别碰|无需|不需要|不加|不配|放弃|拒绝|"
    r"不想|不愿|不打算|不准备|不用|无须)"
)
_POSITIVE_RE = re.compile(
    r"(?:偏好|看好|选择|选|投资|买入|配置|关注|重点|倾向|侧重|聚焦|布局|加仓|增持|"
    r"考虑|只买|仅买|包括|包含|引入|纳入)"
)
_POSTFIX_NEGATION_RE = re.compile(
    r"^\s*(?:都|也|均|全部)?\s*(?:不要|不买|不投|不选|不配置|不碰|不参与|不含|不纳入|"
    r"不考虑|不想要|不看好|看空|排除|剔除|回避|避开|去掉|去除|不加|别买|别碰|放弃|拒绝)"
)
_TRAILING_NEGATION_RE = re.compile(
    r"(?:都|也|均|全部)?\s*(?:不要|不买|不投|不选|不配置|不碰|不参与|不含|不纳入|"
    r"不考虑|不想要|不看好|看空|排除|剔除|回避|避开|去掉|去除|不加|别买|别碰|放弃|拒绝)"
    r"\s*(?:了|的)?\s*$"
)
_CLAUSE_SPLIT_RE = re.compile(
    r"[，,。；;\n]|(?:但是|但|不过|然而|而是|改为|改成|转向|另外|同时)"
    r"|(?:而|却)(?=要|选|买|投|配|看|偏|更|改)"
)

_INTERNAL_METADATA_KEYS = frozenset(
    {"available_date", "source", "report_date", "as_of", "unit", "units"}
)
_SKIP_UNKNOWN_TOKENS = (
    "st",
    "基金",
    "etf",
    "指数",
    "数据",
    "参考",
    "模仿",
    "复制",
    "跟踪",
    "代码",
    "股票",
    "个股",
    "标的",
    "仓位",
    "现金",
    "债券",
    "大盘",
    "小盘",
    "高波动",
    "低波动",
    "红利",
    "成长",
    "价值",
    "质量",
    "动量",
    "均衡",
    "分散",
    "风险",
    "收益",
    "波动",
    "回撤",
    "估值",
)


def normalize_industry_name(value: Any) -> str:
    """把行业别名归一化到证监会门类；未知的更细行业保持原样。"""

    text = str(value).strip()
    if text in _INDUSTRY_ALIASES:
        return _INDUSTRY_ALIASES[text]
    return text


def _split_clauses(text: str) -> list[tuple[int, str]]:
    clauses: list[tuple[int, str]] = []
    last = 0
    for match in _CLAUSE_SPLIT_RE.finditer(text):
        clauses.append((last, text[last : match.start()]))
        last = match.end()
    clauses.append((last, text[last:]))
    return clauses


def _negation_scopes(clause: str) -> list[tuple[int, int]]:
    """返回否定动词的语义范围 [start, end)；遇到新的正向偏好词即结束。"""

    scopes: list[tuple[int, int]] = []
    for match in _NEGATION_RE.finditer(clause):
        end = len(clause)
        for positive in _POSITIVE_RE.finditer(clause, match.end()):
            gap = clause[match.end() : positive.start()]
            # “不要投资银行”“不要选择银行”中紧邻否定词的动词属于被否定动作本身。
            if gap.strip() == "":
                continue
            end = positive.start()
            break
        scopes.append((match.end(), end))
    return scopes


def _hit_is_negated(
    clause: str,
    start: int,
    end: int,
    neg_scopes: list[tuple[int, int]],
) -> bool:
    if any(scope_start <= start < scope_end for scope_start, scope_end in neg_scopes):
        return True
    postfix = _POSTFIX_NEGATION_RE.match(clause[end : end + 8])
    if not postfix:
        return False
    remainder = clause[end + postfix.end() :]
    # “看好银行不要地产”：紧邻的“不要”如果后面还有另一个行业/主题词，
    # 它更可能修饰后面的词，而不是当前词；避免把前一个正向词误判为排除。
    return not _contains_scope_keyword(remainder)


def _contains_scope_keyword(text: str) -> bool:
    if not text:
        return False
    return any(
        keyword in text
        for keyword in (*_INDUSTRY_ALIASES, *_AMBIGUOUS_SCOPE_KEYWORDS)
    )


def _clean_unknown_target(segment: str) -> str:
    text = segment.strip(" \t\r\n　，,。；;：:、（）()")
    text = re.sub(
        r"^(?:投资|买入|持有|配置|选择|选|买|考虑|关注|任何|所有|全部|一些|一下)",
        "",
        text,
    )
    for _ in range(2):
        text = re.sub(r"(?:行业|板块|股票|个股|公司|类|股|的|等)$", "", text).strip()
    return text.strip("的")


def _should_skip_unknown(value: str) -> bool:
    if not (2 <= len(value) <= 10):
        return True
    if not re.search(r"[\u4e00-\u9fff]", value):
        return True
    if not re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9*]+", value):
        return True
    lower = value.lower()
    return any(token in lower for token in _SKIP_UNKNOWN_TOKENS)


def _scope_mentions(text: str) -> dict[str, list[str]]:
    """抽取行业/主题的正向与排除提及，以及无法精确执行的排除对象。"""

    result: dict[str, list[str]] = {
        "industries": [],
        "excluded_industries": [],
        "themes": [],
        "excluded_themes": [],
        "unknown_exclusions": [],
    }
    if not text:
        return result
    for _, raw_clause in _split_clauses(text):
        clause = raw_clause.strip()
        if not clause:
            continue
        neg_scopes = _negation_scopes(clause)
        trailing = _TRAILING_NEGATION_RE.search(clause)
        if trailing:
            prefix = clause[: trailing.start()]
            if prefix.strip() and not _POSITIVE_RE.search(prefix):
                neg_scopes.append((0, trailing.start()))
        hits: list[tuple[str, str, str | None, int, int]] = []
        for keyword, industry in _INDUSTRY_ALIASES.items():
            for match in re.finditer(re.escape(keyword), clause):
                if keyword == "保险" and clause[match.end() :].startswith("起见"):
                    continue
                hits.append(("industry", keyword, industry, match.start(), match.end()))
        for keyword in _AMBIGUOUS_SCOPE_KEYWORDS:
            for match in re.finditer(re.escape(keyword), clause):
                hits.append(("theme", keyword, None, match.start(), match.end()))
        known_spans: list[tuple[int, int]] = []
        for kind, keyword, industry, start, end in hits:
            negated = _hit_is_negated(clause, start, end, neg_scopes)
            known_spans.append((start, end))
            if kind == "industry" and industry is not None:
                bucket = (
                    result["excluded_industries"]
                    if negated
                    else result["industries"]
                )
                if industry not in bucket:
                    bucket.append(industry)
            else:
                bucket = result["excluded_themes"] if negated else result["themes"]
                if keyword not in bucket:
                    bucket.append(keyword)

        def inspect_scopes(scopes: list[tuple[int, int]]) -> None:
            for scope_start, scope_end in scopes:
                scope_text = clause[scope_start:scope_end]
                if not scope_text.strip():
                    continue
                for segment in re.split(
                    r"(?:以及|还有|和|与|及|、|/|或)", scope_text
                ):
                    candidate = _clean_unknown_target(segment)
                    if not candidate:
                        continue
                    if any(
                        keyword in candidate
                        for keyword in (*_INDUSTRY_ALIASES, *_AMBIGUOUS_SCOPE_KEYWORDS)
                    ):
                        continue
                    if _should_skip_unknown(candidate):
                        continue
                    if candidate not in result["unknown_exclusions"]:
                        result["unknown_exclusions"].append(candidate)

        inspect_scopes(neg_scopes)
        # 后置否定且整句没有已知行业/主题词，例如“白酒不要”。
        if not hits:
            for match in _NEGATION_RE.finditer(clause):
                if not _POSTFIX_NEGATION_RE.match(clause[match.start() :]):
                    continue
                prefix = clause[: match.start()]
                for segment in re.split(
                    r"[\s，,。；;、]|(?:以及|还有|和|与|及|/|或)", prefix
                ):
                    candidate = _clean_unknown_target(segment)
                    if not candidate:
                        continue
                    if any(
                        keyword in candidate
                        for keyword in (*_INDUSTRY_ALIASES, *_AMBIGUOUS_SCOPE_KEYWORDS)
                    ):
                        continue
                    if _should_skip_unknown(candidate):
                        continue
                    if candidate not in result["unknown_exclusions"]:
                        result["unknown_exclusions"].append(candidate)
    return result


def _fund_code_matches(text: str) -> list[tuple[str, int, int, bool]]:
    """返回基金代码提及 (code, start, end, negated)。"""

    matches: list[tuple[str, int, int, bool]] = []
    seen: set[tuple[str, int, int]] = set()
    for pattern in _FUND_CODE_PATTERNS:
        for match in pattern.finditer(text):
            code = match.group(1)
            start, end = match.span(1)
            # “参考000300指数”是宽基指数而非基金；“参考基金000300”才是基金。
            if code in _KNOWN_INDEX_CODES and not _has_fund_context(
                text, start, end
            ):
                continue
            key = (code, start, end)
            if key in seen:
                continue
            seen.add(key)
            matches.append((code, start, end, _span_negated(text, start, end)))
    for match in _CODE_PATTERN.finditer(text):
        code = match.group(1)
        start, end = match.span(1)
        if any(existing_start <= start and end <= existing_end for _, existing_start, existing_end, _ in matches):
            continue
        if _has_fund_context(text, start, end):
            key = (code, start, end)
            if key not in seen:
                seen.add(key)
                matches.append((code, start, end, _span_negated(text, start, end)))
    matches.sort(key=lambda item: item[1])
    return matches


def _has_fund_context(text: str, start: int, end: int) -> bool:
    before = text[max(0, start - 8) : start]
    after = text[end : end + 8]
    return bool(re.search(r"(?:基金|ETF|etf|公募)", before)) or bool(
        re.match(r"\s*(?:基金|ETF|etf)", after)
    )


def _span_negated(text: str, start: int, end: int) -> bool:
    for offset, clause in _split_clauses(text):
        if offset <= start and end <= offset + len(clause):
            local_start = start - offset
            local_end = end - offset
            neg_scopes = _negation_scopes(clause)
            trailing = _TRAILING_NEGATION_RE.search(clause)
            if trailing and not _POSITIVE_RE.search(clause[: trailing.start()]):
                neg_scopes.append((0, trailing.start()))
            return _hit_is_negated(clause, local_start, local_end, neg_scopes)
    return False


def _extract_stock_codes(text: str) -> tuple[list[str], list[str]]:
    """抽取正向股票代码与显式排除的股票代码；基金/指数代码不进入股票池。"""

    fund_spans = [(start, end) for _, start, end, _ in _fund_code_matches(text)]
    positive: list[str] = []
    excluded: list[str] = []
    for match in _CODE_PATTERN.finditer(text):
        code = match.group(1)
        start, end = match.span(1)
        if any(fund_start <= start and end <= fund_end for fund_start, fund_end in fund_spans):
            continue
        following = text[end : end + 3]
        preceding = text[max(0, start - 4) : start]
        if re.match(r"\s*(?:元|万|亿|块)", following):
            continue
        if re.search(r"(?:资金|金额|预算|本金|投入)", preceding):
            continue
        if code in _KNOWN_INDEX_CODES:
            continue
        negated = _span_negated(text, start, end)
        bucket = excluded if negated else positive
        if code not in bucket:
            bucket.append(code)
    positive = [code for code in positive if code not in excluded]
    return positive, excluded


_METRIC_OP_MAP = {
    "低于": "lt",
    "小于": "lt",
    "<": "lt",
    "不超过": "lte",
    "不高于": "lte",
    "≤": "lte",
    "<=": "lte",
    "以下": "lte",
    "以内": "lte",
    "高于": "gt",
    "大于": "gt",
    "超过": "gt",
    ">": "gt",
    "不低于": "gte",
    "≥": "gte",
    ">=": "gte",
    "以上": "gte",
}
_METRIC_SPECS: dict[str, tuple[str, str]] = {
    "市盈率": ("pe_ttm", "valuation"),
    "pe_ttm": ("pe_ttm", "valuation"),
    "pe": ("pe_ttm", "valuation"),
    "市净率": ("pb", "valuation"),
    "pb": ("pb", "valuation"),
    "净资产收益率": ("roe", "fundamental"),
    "roe_ttm": ("roe", "fundamental"),
    "roe": ("roe", "fundamental"),
}
_METRIC_PATTERN = re.compile(
    r"(?P<metric>市盈率|市净率|净资产收益率|"
    r"(?<![A-Za-z_])(?:pe_ttm|pe|pb|roe_ttm|roe)(?![A-Za-z_]))"
    r"\s*(?:[（(]?(?:ttm|TTM)[)）]?)?\s*(?:[（(]%[)）])?\s*"
    r"(?P<op>不超过|不高于|不低于|低于|小于|高于|大于|超过|≥|>=|≤|<=|<|>|以下|以内|以上)"
    r"\s*(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>%|％|倍)?",
    re.IGNORECASE,
)
_METRIC_SUFFIX_PATTERN = re.compile(
    r"(?P<metric>市盈率|市净率|净资产收益率|"
    r"(?<![A-Za-z_])(?:pe_ttm|pe|pb|roe_ttm|roe)(?![A-Za-z_]))"
    r"\s*(?:[（(]?(?:ttm|TTM)[)）]?)?\s*(?:[（(]%[)）])?\s*"
    r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>%|％|倍)?\s*(?P<op>以下|以内|以上)",
    re.IGNORECASE,
)


def _extract_metric_filters(text: str) -> list[dict[str, Any]]:
    """从自然语言中抽取 PE/PB/ROE 阈值，供 plan 转为可执行/不可执行条件。"""

    if not text:
        return []
    raw_items: list[tuple[str, str, float, str, str]] = []
    for pattern in (_METRIC_PATTERN, _METRIC_SUFFIX_PATTERN):
        for match in pattern.finditer(text):
            metric = match.group("metric").lower()
            spec = _METRIC_SPECS.get(metric)
            if spec is None:
                continue
            field, group = spec
            operator = _METRIC_OP_MAP.get(match.group("op"))
            if operator is None:
                continue
            try:
                value = float(match.group("value"))
            except (TypeError, ValueError):
                continue
            unit = match.group("unit") or ""
            if field == "roe" and (unit in {"%", "％"} or value > 1.0):
                value = value / 100.0
            if field in {"pe_ttm", "pb"} and unit in {"%", "％"}:
                # PE/PB 的“%”不是合理单位，避免把 20% 解释成 PE=0.2。
                continue
            raw_items.append((field, operator, round(value, 10), group, match.group(0)))

    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str, float]] = set()
    for field, operator, value, group, label in raw_items:
        key = (field, operator, value)
        if key in seen:
            continue
        seen.add(key)
        result.append(
            {
                "field": field,
                "operator": operator,
                "value": value,
                "group": group,
                "label": label,
            }
        )
    return result


def _volatility_number(match: re.Match[str]) -> tuple[float, float] | None:
    """返回 (小数波动率, 百分比展示值)。"""

    percent = match.group(1) or match.group(3)
    decimal = match.group(2)
    if percent is not None:
        value = float(percent) / 100.0
        return value, float(percent)
    if decimal is not None:
        value = float(decimal)
        return value, value * 100.0
    return None


def _drawdown_number(match: re.Match[str]) -> tuple[float, float] | None:
    percent = match.group(1) or match.group(3)
    decimal = match.group(2)
    if percent is not None:
        value = float(percent) / 100.0
        return value, float(percent)
    if decimal is not None:
        value = float(decimal)
        return value, value * 100.0
    return None


def parse_intent_heuristic(raw_text: str, *, default_as_of: date | None = None) -> ParsedIntent:
    """确定性兜底解析器。

    真实运行由研究总监 LLM 完成解析；本函数用于 MockLLM、离线测试和
    LLM 输出缺少解析结果时的保守兜底。它只抽取明确写出的信息。
    """

    text = (raw_text or "").strip()
    lower = text.lower()
    scope = _scope_mentions(text)

    reference_fund_code, no_reference_fund = _fund_reference(text)
    positive_codes, excluded_codes = _extract_stock_codes(text)

    capital: float | None = None
    capital_match = _CAPITAL_PATTERN.search(text) or _GENERIC_CAPITAL_PATTERN.search(text)
    if capital_match:
        number = float(capital_match.group(1))
        unit = capital_match.group(2) or ""
        multiplier = 100_000_000.0 if unit == "亿" else 10_000.0 if unit == "万" else 1.0
        capital = number * multiplier
        if capital <= 0:
            capital = None

    holding_match = _HOLDING_PATTERN.search(text)
    target_holding_count = int(holding_match.group(1)) if holding_match else None
    if target_holding_count is not None:
        target_holding_count = max(1, min(30, target_holding_count))
    weight_match = _WEIGHT_CAP_PATTERN.search(text)
    max_stock_weight = (
        max(0.01, min(1.0, float(weight_match.group(1)) / 100.0))
        if weight_match
        else None
    )

    volatility_tolerance: str | None = None
    max_volatility: float | None = None
    volatility_match = _VOLATILITY_PATTERN.search(text)
    if volatility_match:
        parsed_vol = _volatility_number(volatility_match)
        if parsed_vol is not None:
            max_volatility, display = parsed_vol
            volatility_tolerance = f"年化波动不超过{display:g}%"
    if volatility_tolerance is None:
        if "低波" in text or "低风险" in text or "稳健" in text or "保守" in text:
            volatility_tolerance = "低波动"
        elif "中风险" in text or "中等风险" in text:
            volatility_tolerance = "中"
        elif "高风险" in text or "激进" in text:
            volatility_tolerance = "高"

    max_drawdown: float | None = None
    drawdown_match = _DRAWDOWN_PATTERN.search(text)
    if drawdown_match:
        parsed_drawdown = _drawdown_number(drawdown_match)
        if parsed_drawdown is not None:
            max_drawdown = parsed_drawdown[0]

    if any(word in text for word in ("低波", "稳健", "保守", "防守")):
        selection_method = "低波动"
    elif any(word in text for word in ("动量", "趋势", "强势")):
        selection_method = "动量"
    elif any(word in text for word in ("价值", "低估", "低估值")):
        selection_method = "价值"
    elif any(word in text for word in ("质量", "高质量", "盈利质量")):
        selection_method = "质量"
    elif any(word in text for word in ("成长", "高增长")):
        selection_method = "成长"
    elif any(word in text for word in ("均衡", "分散", "均衡分散")):
        selection_method = "均衡分散"
    else:
        selection_method = None

    scope_candidates: list[str] = [
        *scope["industries"],
        *scope["themes"],
    ]
    investment_scope = "、".join(dict.fromkeys(scope_candidates)) or None

    ambiguities: list[str] = []
    if not positive_codes and not reference_fund_code:
        ambiguities.append(
            "未给出具体股票代码或参考基金；将使用系统默认研究股票池，建议补充股票代码/行业范围。"
        )
    theme_words = [
        *scope["themes"],
        *scope["excluded_themes"],
    ]
    if theme_words:
        ambiguities.append(
            "行业/主题关键词（"
            + "、".join(dict.fromkeys(theme_words))
            + "）超过当前证监会门类行业数据的精确解析范围，"
            "部分关键词只能作为风格说明或需补充数据后执行。"
        )
    if scope["excluded_themes"]:
        ambiguities.append(
            "主题排除「"
            + "、".join(scope["excluded_themes"])
            + "」无法在证监会门类数据下精确执行，未映射为行业过滤。"
        )
    if scope["unknown_exclusions"]:
        ambiguities.append(
            "无法精确执行排除条件「"
            + "、".join(scope["unknown_exclusions"])
            + "」：当前缺少细分行业/成分股/名称数据，未静默忽略。"
        )
    conflicts = [item for item in scope["industries"] if item in scope["excluded_industries"]]
    if conflicts:
        ambiguities.append(
            "同一证监会门类「"
            + "、".join(conflicts)
            + "」同时被纳入和排除，需更细行业/成分股数据才能精确处理，未执行该排除。"
        )
    if (
        reference_fund_code is None
        and not no_reference_fund
        and re.search(r"(?:模仿|参考|复制|跟踪|对照).{0,12}基金", text)
    ):
        ambiguities.append("提及参考基金但未给出 6 位基金代码，无法校验和加载该基金。")

    metric_filters = _extract_metric_filters(text)
    valuation_filters = [
        {key: item[key] for key in ("field", "operator", "value")}
        for item in metric_filters
        if item["group"] == "valuation"
    ]
    fundamental_filters = [
        {key: item[key] for key in ("field", "operator", "value")}
        for item in metric_filters
        if item["group"] == "fundamental"
    ]

    constraints: dict[str, Any] = {}
    if target_holding_count is not None:
        constraints["target_holding_count"] = target_holding_count
    if max_stock_weight is not None:
        constraints["max_stock_weight"] = max_stock_weight
    if volatility_tolerance:
        constraints["volatility_tolerance"] = volatility_tolerance
    if max_volatility is not None:
        constraints["max_volatility"] = round(max_volatility, 10)
    if max_drawdown is not None:
        constraints["max_drawdown"] = round(max_drawdown, 10)
    if _ST_EXCLUSION_PATTERN.search(lower):
        constraints["exclude_st"] = True
    if no_reference_fund:
        constraints["no_reference_fund"] = True
    if scope["industries"]:
        constraints["industries"] = list(scope["industries"])
    if scope["themes"]:
        constraints["themes"] = list(scope["themes"])
    if scope["excluded_industries"]:
        constraints["exclude_industries"] = list(scope["excluded_industries"])
    if scope["excluded_themes"]:
        constraints["excluded_themes"] = list(scope["excluded_themes"])
    if scope["unknown_exclusions"]:
        constraints["unknown_exclusions"] = list(scope["unknown_exclusions"])
    if excluded_codes:
        constraints["exclude_symbols"] = excluded_codes
    if valuation_filters:
        constraints["valuation_filters"] = valuation_filters
    if fundamental_filters:
        constraints["fundamental_filters"] = fundamental_filters

    as_of = default_as_of
    date_match = _DATE_PATTERN.search(text)
    if date_match:
        try:
            as_of = date(
                int(date_match.group(1)),
                int(date_match.group(2)),
                int(date_match.group(3)),
            )
        except ValueError:
            as_of = default_as_of

    core_conditions: list[str] = []
    if investment_scope:
        core_conditions.append(f"投资范围：{investment_scope}")
    if selection_method:
        core_conditions.append(f"选股方式：{selection_method}")
    if capital is not None:
        core_conditions.append(f"可用资金：{capital}")
    if volatility_tolerance:
        core_conditions.append(f"波动容忍：{volatility_tolerance}")
    if max_drawdown is not None:
        core_conditions.append(f"最大回撤容忍：{max_drawdown:.2%}")
    if target_holding_count:
        core_conditions.append(f"最多持有：{target_holding_count} 只")
    if max_stock_weight is not None:
        core_conditions.append(f"单票上限：{max_stock_weight:.2%}")
    if reference_fund_code:
        core_conditions.append(f"参考基金：{reference_fund_code}")
    if scope["excluded_industries"]:
        core_conditions.append(f"排除行业：{'、'.join(scope['excluded_industries'])}")
    if excluded_codes:
        core_conditions.append(f"排除股票：{'、'.join(excluded_codes)}")
    if scope["excluded_themes"]:
        core_conditions.append(f"排除主题（待细化）：{'、'.join(scope['excluded_themes'])}")
    if scope["unknown_exclusions"]:
        core_conditions.append(f"排除条件（不可精确执行）：{'、'.join(scope['unknown_exclusions'])}")
    for item in metric_filters:
        core_conditions.append(
            f"{item['label']}（{item['field']} {item['operator']} {item['value']}）"
        )

    parts: list[str] = []
    if reference_fund_code:
        parts.append(f"模仿公募基金 {reference_fund_code}")
    if investment_scope:
        parts.append(f"投资范围倾向 {investment_scope}")
    if selection_method:
        parts.append(f"选股方式为 {selection_method}")
    if capital is not None:
        parts.append(f"可用资金 {capital:.0f} 元")
    if volatility_tolerance:
        parts.append(f"可接受波动 {volatility_tolerance}")
    if target_holding_count:
        parts.append(f"最多持有 {target_holding_count} 只")
    if scope["excluded_industries"]:
        parts.append(f"排除行业 {'、'.join(scope['excluded_industries'])}")
    if scope["excluded_themes"]:
        parts.append(f"排除主题 {'、'.join(scope['excluded_themes'])}")
    if scope["unknown_exclusions"]:
        parts.append(f"排除条件 {'、'.join(scope['unknown_exclusions'])}（待数据确认）")
    if excluded_codes:
        parts.append(f"排除股票 {'、'.join(excluded_codes)}")
    if not parts:
        parts.append("按默认均衡分散方式构建研究性组合")
    return ParsedIntent(
        raw_text=text,
        summary="；".join(parts) + "。",
        task_mode="portfolio_build",
        reference_fund_code=reference_fund_code,
        universe=positive_codes,
        investment_scope=investment_scope,
        selection_method=selection_method,
        available_capital=capital,
        volatility_tolerance=volatility_tolerance,
        investment_notes=text or None,
        as_of=as_of,
        core_conditions=core_conditions,
        constraints=constraints,
        ambiguities=ambiguities,
        assumptions=[
            "所有筛选和因子计算只使用 as_of 前可得数据。",
            "未提供可用资金时按默认 8 只候选上限构建，任何情况下不超过 30 只。",
            "显式排除条件只在快照数据可验证时执行；无法验证的排除会写入歧义和数据限制，不会静默忽略。",
        ],
    )


def _fund_reference(text: str) -> tuple[str | None, bool]:
    """返回 (参考基金代码, 是否显式不参考基金)。"""

    if _NEGATED_REFERENCE.search(text):
        return None, True
    matches = _fund_code_matches(text)
    negated = False
    for code, _start, _end, is_negated in matches:
        if is_negated:
            negated = True
            continue
        return code, False
    return None, negated


def _symbol_metadata_map(
    snapshot: Snapshot,
    universe: list[str],
) -> dict[str, dict[str, Any]]:
    """合并快照 stock_metadata 与 additional_data 中的 as_of 前字段。"""

    additional = snapshot.additional_data or {}
    result: dict[str, dict[str, Any]] = {symbol: {} for symbol in universe}
    for section in ("metadata", "valuation", "fundamentals", "market_cap"):
        payload = additional.get(section)
        if not isinstance(payload, dict):
            continue
        for symbol in universe:
            item = payload.get(symbol)
            if isinstance(item, dict):
                result[symbol].update(item)
        if section == "metadata" and isinstance(payload.get("symbols"), dict):
            for symbol in universe:
                item = payload["symbols"].get(symbol)
                if isinstance(item, dict):
                    result[symbol].update(item)
    for symbol in universe:
        item = additional.get(symbol)
        if isinstance(item, dict):
            result[symbol].update(item)
        item = (snapshot.stock_metadata or {}).get(symbol)
        if isinstance(item, dict):
            result[symbol].update(item)
    return result


def _available_fields(
    snapshot: Snapshot,
    universe: list[str],
    metadata_map: dict[str, dict[str, Any]],
) -> list[str]:
    fields = ["symbol"]
    if any(snapshot.stock_industries.get(symbol) for symbol in universe) or any(
        values.get("industry") for values in metadata_map.values()
    ):
        fields.append("industry")
    fields.extend(
        [
            "close",
            "momentum_20d",
            "momentum_60d",
            "volatility_60d",
            "low_volatility_60d",
            "max_drawdown_90d",
            "short_term_reversal_5d",
            "sharpe_60d",
        ]
    )

    def add(*names: str) -> None:
        for name in names:
            if name and name not in fields:
                fields.append(name)

    seen: set[str] = set()
    for values in metadata_map.values():
        for key in values:
            if key not in _INTERNAL_METADATA_KEYS:
                seen.add(str(key))
    for key in sorted(seen):
        add(key)
    if seen & {"pe", "pe_ttm", "valuation", "ep"}:
        add("valuation", "pe_ttm", "pe")
    if "ps_ttm" in seen:
        add("ps_ttm")
    if "pb" in seen:
        add("pb")
    if seen & {"ep", "bp"}:
        add("ep", "bp")
    if seen & {"roe", "roe_ttm"}:
        add("fundamentals", "roe", "roe_ttm")
    if seen & {"net_profit_growth", "profit_growth"}:
        add("fundamentals", "net_profit_growth", "profit_growth")
    if "revenue_growth" in seen:
        add("fundamentals", "revenue_growth")
    if "debt_ratio" in seen:
        add("fundamentals", "debt_ratio")
    if seen & {"total_mv", "market_cap"}:
        add("market_cap", "total_mv")
    if "beta" in seen:
        add("beta")
    if "name" in seen:
        add("name")
    if "listing_date" in seen:
        add("listing_date")
    if "is_st" in seen:
        add("is_st")
    elif universe and all(
        "name" in metadata_map.get(symbol, {}) for symbol in universe
    ):
        # 全部股票都有名称时，可由 ST/*ST 名称标记推断 is_st。
        add("is_st")
    return fields


def _default_holding_count(available_capital: float | None, universe_size: int) -> int:
    if universe_size <= 0:
        return 0
    if available_capital is None:
        return min(8, universe_size, 30)
    if available_capital < 100_000:
        target = 5
    elif available_capital < 500_000:
        target = 8
    elif available_capital < 2_000_000:
        target = 12
    else:
        target = 20
    return min(target, universe_size, 30)


def _ask_action(
    dataset: str,
    fields: list[str],
    reason: str,
    *,
    symbols: str = "candidate_universe",
    required: bool = True,
    extra: str | None = None,
) -> str:
    text = (
        f"ask 建议：dataset={dataset}；symbols={symbols}；"
        f"fields=[{', '.join(fields)}]；required={'true' if required else 'false'}；"
        f"reason={reason}"
    )
    if extra:
        text += f"；说明：{extra}"
    return text


def _merge_metric_filters(
    raw_text: str,
    constraints: dict[str, Any],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str, float]] = set()
    candidates = list(_extract_metric_filters(raw_text))
    for key in ("valuation_filters", "fundamental_filters"):
        raw_items = constraints.get(key)
        if not isinstance(raw_items, list):
            continue
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            field = str(item.get("field") or "")
            operator = str(item.get("operator") or "")
            try:
                value = float(item.get("value"))
            except (TypeError, ValueError):
                continue
            group = "valuation" if field in {"pe", "pe_ttm", "pb"} else "fundamental"
            candidates.append(
                {
                    "field": field,
                    "operator": operator,
                    "value": round(value, 10),
                    "group": group,
                    "label": f"{field} {operator} {value:g}",
                }
            )
    for item in candidates:
        field = str(item.get("field") or "")
        operator = str(item.get("operator") or "")
        if field not in {"pe_ttm", "pe", "pb", "roe", "roe_ttm"}:
            continue
        if operator not in {"lt", "lte", "gt", "gte", "eq", "ne", "between"}:
            continue
        try:
            value = float(item.get("value"))
        except (TypeError, ValueError):
            continue
        key = (field, operator, round(value, 10))
        if key in seen:
            continue
        seen.add(key)
        result.append(
            {
                "field": field,
                "operator": operator,
                "value": round(value, 10),
                "group": item.get("group") or "valuation",
                "label": item.get("label") or f"{field} {operator} {value:g}",
            }
        )
    return result


def build_stock_selection_plan(
    intent: ParsedIntent | None,
    snapshot: Snapshot,
    request: Any | None = None,
) -> StockSelectionPlan:
    """按 stock-selection skill 的规则把意图转成可执行筛选条件。

    条件只覆盖当前快照或 ask 后真正可计算的字段；无法执行的字段保留为
    `executable=False` 并写入 data_limitations，避免静默编造数据。
    """

    if intent is None and request is not None:
        request_text = getattr(request, "user_request_text", None)
        if isinstance(request_text, str) and request_text.strip():
            intent = parse_intent_heuristic(
                request_text,
                default_as_of=getattr(request, "as_of", None),
            )
        else:
            intent = ParsedIntent(
                raw_text="",
                summary="",
                task_mode="portfolio_build",
                investment_scope=getattr(request, "investment_scope", None),
                selection_method=getattr(request, "strategy_template", None),
                available_capital=getattr(request, "available_capital", None),
                volatility_tolerance=getattr(request, "volatility_tolerance", None),
                investment_notes=getattr(request, "investment_notes", None),
                as_of=getattr(request, "as_of", None),
            )

    constraints = dict(intent.constraints if intent else {})
    request_texts = [
        getattr(request, "user_request_text", None) if request is not None else None,
        getattr(request, "investment_notes", None) if request is not None else None,
    ]
    raw_texts = [
        intent.raw_text if intent else None,
        intent.investment_notes if intent else None,
        *request_texts,
    ]
    raw_text = " ".join(
        dict.fromkeys(
            item.strip()
            for item in raw_texts
            if isinstance(item, str) and item.strip()
        )
    )
    scope_texts = [
        intent.investment_scope if intent else None,
        intent.selection_method if intent else None,
        getattr(request, "investment_scope", None) if request is not None else None,
        getattr(request, "strategy_template", None) if request is not None else None,
        getattr(request, "volatility_tolerance", None) if request is not None else None,
    ]
    scope_text = " ".join(
        dict.fromkeys(
            item.strip()
            for item in scope_texts
            if isinstance(item, str) and item.strip()
        )
    )
    raw_scope = _scope_mentions(raw_text)
    declared_scope = _scope_mentions(scope_text)
    raw_positive_codes, raw_excluded_codes = _extract_stock_codes(raw_text)

    # ------------------------------------------------------------------
    # 候选股票池：显式用户代码 > 快照股票池；仅保留有行情的标的。
    # ------------------------------------------------------------------
    snapshot_prices = {bar.symbol for bar in snapshot.stock_prices}
    base_universe = [
        symbol
        for symbol in dict.fromkeys(snapshot.user_universe)
        if symbol in snapshot_prices
    ]
    if not base_universe and request is not None:
        base_universe = [
            symbol
            for symbol in dict.fromkeys(
                getattr(request, "universe", []) or []
            )
            if symbol in snapshot_prices
        ]
    intent_codes = [
        *[
            str(symbol).strip()
            for symbol in (intent.universe if intent else [])
            if str(symbol).strip()
        ],
        *raw_positive_codes,
    ]
    intent_codes = list(dict.fromkeys(intent_codes))
    explicit_codes = [symbol for symbol in intent_codes if symbol in snapshot_prices]
    missing_codes = [symbol for symbol in intent_codes if symbol not in snapshot_prices]
    explicit_universe = bool(explicit_codes)
    universe = explicit_codes if explicit_codes else base_universe

    ambiguities = list(intent.ambiguities if intent else [])
    data_limitations: list[str] = []
    fallback_actions: list[str] = []

    def add_ambiguity(message: str) -> None:
        if message and message not in ambiguities:
            ambiguities.append(message)

    def add_limitation(message: str) -> None:
        if message and message not in data_limitations:
            data_limitations.append(message)

    def add_action(message: str) -> None:
        if message and message not in fallback_actions:
            fallback_actions.append(message)

    if explicit_codes:
        add_limitation("候选股票池按用户显式给出的股票代码限定，未覆盖全市场。")
    if missing_codes:
        add_ambiguity(
            "用户给出的股票代码 "
            + "、".join(missing_codes)
            + " 在快照中没有可用行情，已从候选池剔除。"
        )
    if not explicit_codes and not universe:
        add_limitation("候选股票池为空：快照没有可用行情，且用户未提供可验证的股票代码。")
    if not explicit_universe and not (intent and intent.reference_fund_code):
        add_limitation(
            "未显式提供股票池时使用默认沪深300成分样本池或环境变量指定池，"
            "存在样本选择偏差，不代表全市场。"
        )

    metadata_map = _symbol_metadata_map(snapshot, universe)
    industry_map: dict[str, str] = {}
    missing_industry: list[str] = []
    for symbol in universe:
        raw_industry = snapshot.stock_industries.get(symbol)
        if not raw_industry:
            raw_industry = metadata_map.get(symbol, {}).get("industry")
        if raw_industry:
            industry_map[symbol] = normalize_industry_name(raw_industry)
        else:
            missing_industry.append(symbol)
    industry_values = set(industry_map.values())
    has_industry = bool(industry_map)
    available_fields = _available_fields(snapshot, universe, metadata_map)
    has_valuation = any(
        key in available_fields
        for key in ("pe", "pe_ttm", "pb", "ps_ttm", "ep", "bp", "valuation")
    )
    has_fundamentals = any(
        key in available_fields
        for key in (
            "roe",
            "roe_ttm",
            "net_profit_growth",
            "profit_growth",
            "revenue_growth",
            "debt_ratio",
            "fundamentals",
        )
    )
    has_market_cap = any(
        key in available_fields for key in ("market_cap", "total_mv")
    )

    # ------------------------------------------------------------------
    # 行业/主题：显式排除优先于正向范围，但同一门类同时被纳入/排除时
    # 说明是更细口径冲突，不执行整门类排除，避免误删用户明确看好的行业。
    # ------------------------------------------------------------------
    declared_positive = list(declared_scope["industries"])
    for item in constraints.get("industries") or []:
        canonical = normalize_industry_name(item)
        if canonical and canonical not in declared_positive:
            declared_positive.append(canonical)
    declared_excluded = list(
        dict.fromkeys(
            [
                *raw_scope["excluded_industries"],
                *declared_scope["excluded_industries"],
                *[
                    normalize_industry_name(item)
                    for item in (constraints.get("exclude_industries") or [])
                    if str(item).strip()
                ],
            ]
        )
    )
    positive_industries = list(raw_scope["industries"])
    for item in declared_positive:
        if item not in positive_industries and item not in raw_scope["excluded_industries"]:
            positive_industries.append(item)

    conflict_industries: list[str] = []
    executable_excluded: list[str] = []
    finer_excluded: list[str] = []
    for industry in declared_excluded:
        if industry in positive_industries:
            if industry not in conflict_industries:
                conflict_industries.append(industry)
        elif industry in _KNOWN_SECTORS or industry in industry_values:
            if industry not in executable_excluded:
                executable_excluded.append(industry)
        elif industry not in finer_excluded:
            finer_excluded.append(industry)

    executable_industries: list[str] = []
    finer_industries: list[str] = []
    for industry in positive_industries:
        if industry in _KNOWN_SECTORS or industry in industry_values:
            if industry not in executable_industries:
                executable_industries.append(industry)
        elif industry not in finer_industries:
            finer_industries.append(industry)

    positive_themes = list(raw_scope["themes"])
    excluded_themes = list(
        dict.fromkeys(
            [
                *raw_scope["excluded_themes"],
                *declared_scope["excluded_themes"],
                *[
                    str(item).strip()
                    for item in (constraints.get("excluded_themes") or [])
                    if str(item).strip()
                ],
            ]
        )
    )
    for item in [
        *declared_scope["themes"],
        *[
            str(theme).strip()
            for theme in (constraints.get("themes") or [])
            if str(theme).strip()
        ],
    ]:
        if item not in positive_themes and item not in excluded_themes:
            positive_themes.append(item)
    positive_themes = [theme for theme in positive_themes if theme not in excluded_themes]
    unknown_exclusions = list(
        dict.fromkeys(
            [
                *raw_scope["unknown_exclusions"],
                *[
                    str(item).strip()
                    for item in (constraints.get("unknown_exclusions") or [])
                    if str(item).strip()
                ],
            ]
        )
    )

    # ------------------------------------------------------------------
    # 条件构建
    # ------------------------------------------------------------------
    conditions: list[ScreeningCondition] = [
        ScreeningCondition(
            field="symbol",
            operator="in",
            value=universe,
            executable=True,
            rationale="仅使用运行时快照中已有行情的股票池；显式用户代码优先。",
        )
    ]
    excluded_symbols = list(
        dict.fromkeys(
            [
                *[
                    str(code).strip()
                    for code in (constraints.get("exclude_symbols") or [])
                    if str(code).strip()
                ],
                *raw_excluded_codes,
            ]
        )
    )
    if excluded_symbols:
        conditions.append(
            ScreeningCondition(
                field="symbol",
                operator="not_in",
                value=excluded_symbols,
                executable=True,
                rationale="执行用户显式排除的股票代码。",
            )
        )

    if executable_industries:
        conditions.append(
            ScreeningCondition(
                field="industry",
                operator="in",
                value=executable_industries,
                executable=has_industry,
                rationale=(
                    "按快照中证监会门类行业筛选；银行/保险/证券等已映射到金融业。"
                    if has_industry
                    else "快照缺少股票行业映射，行业条件无法执行。"
                ),
            )
        )
        if not has_industry:
            add_limitation("快照缺少股票行业映射，无法执行行业筛选。")
            add_action(
                _ask_action(
                    "stock_metadata",
                    ["name", "industry", "listing_date"],
                    "行业筛选需要股票行业分类。",
                )
            )
        elif missing_industry:
            add_limitation(
                "部分股票缺少行业分类（"
                + "、".join(sorted(missing_industry))
                + "），行业筛选会保守地将其排除。"
            )
            add_action(
                _ask_action(
                    "stock_metadata",
                    ["name", "industry"],
                    "补充缺失股票的行业分类，避免行业筛选误删。",
                    required=False,
                )
            )
    if finer_industries:
        conditions.append(
            ScreeningCondition(
                field="industry",
                operator="in",
                value=finer_industries,
                executable=False,
                rationale="更细行业/主题无法用证监会门类精确匹配，不能编造成分股。",
            )
        )
        add_ambiguity(
            "请求的细分行业/主题「"
            + "、".join(finer_industries)
            + "」无法用当前证监会门类精确匹配，未执行该条件。"
        )
        add_limitation(
            "缺少更细行业或主题成分股数据，细分行业条件未执行："
            + "、".join(finer_industries)
        )
        add_action(
            _ask_action(
                "stock_metadata",
                ["name", "industry"],
                "需要更细行业分类或主题成分股来执行细分行业筛选。",
                required=False,
                extra="可同时通过 extra_symbols 提供主题成分股代码。",
            )
        )
    if executable_excluded:
        conditions.append(
            ScreeningCondition(
                field="industry",
                operator="not_in",
                value=executable_excluded,
                executable=has_industry,
                rationale="执行用户显式排除的行业；按证监会门类匹配。",
            )
        )
        if not has_industry:
            add_limitation(
                "快照缺少股票行业映射，无法执行行业排除："
                + "、".join(executable_excluded)
            )
            add_action(
                _ask_action(
                    "stock_metadata",
                    ["name", "industry"],
                    "行业排除需要股票行业分类。",
                )
            )
        elif missing_industry:
            add_limitation(
                "部分股票缺少行业分类，行业排除会保守地排除这些股票："
                + "、".join(sorted(missing_industry))
            )
    if finer_excluded:
        conditions.append(
            ScreeningCondition(
                field="industry",
                operator="not_in",
                value=finer_excluded,
                executable=False,
                rationale="更细行业/主题排除无法用证监会门类精确执行。",
            )
        )
        add_ambiguity(
            "无法精确执行细分行业/主题排除「"
            + "、".join(finer_excluded)
            + "」，未将其当作证监会门类排除。"
        )
        add_limitation(
            "缺少更细行业/主题成分股数据，排除条件未执行：" + "、".join(finer_excluded)
        )
        add_action(
            _ask_action(
                "stock_metadata",
                ["name", "industry"],
                "细分行业/主题排除需要更细行业分类或成分股数据。",
                required=False,
            )
        )
    for industry in conflict_industries:
        add_ambiguity(
            f"同一证监会门类「{industry}」同时被纳入和排除：当前数据无法在门类内做更细排除，"
            "未执行该排除，需补充细分行业/成分股数据。"
        )
        add_limitation(
            f"未能排除「{industry}」中的细分对象；当前行业分类只到证监会门类。"
        )
        add_action(
            _ask_action(
                "stock_metadata",
                ["name", "industry"],
                "需要在门类内精确排除细分行业或个股。",
                required=False,
                extra="也可提供需排除的具体股票代码。",
            )
        )
    if positive_themes:
        add_limitation(
            "当前行业数据为证监会门类，"
            + "、".join(positive_themes)
            + "等主题无法仅靠门类精确筛选；已保留相关关键词作为风格说明，未伪造主题成分股。"
        )
        add_ambiguity(
            "主题关键词「"
            + "、".join(positive_themes)
            + "」跨越多个门类或需要更细成分数据，未强行映射为单一门类。"
        )
        add_action(
            _ask_action(
                "stock_metadata",
                ["name", "industry"],
                "主题筛选需要更细行业或主题成分股数据。",
                required=False,
                extra="可通过 extra_symbols 提供主题成分股代码，或补充更细行业分类。",
            )
        )
    if excluded_themes:
        add_ambiguity(
            "主题排除「"
            + "、".join(excluded_themes)
            + "」缺少细分行业/成分股数据，未执行精确排除；不会把整个门类误删。"
        )
        add_limitation(
            "主题排除未执行：" + "、".join(excluded_themes) + "；需更细行业或成分股数据。"
        )
        add_action(
            _ask_action(
                "stock_metadata",
                ["name", "industry"],
                "主题排除需要更细行业分类或主题成分股。",
                required=False,
                extra="可同时提供需排除的具体股票代码。",
            )
        )
    if unknown_exclusions:
        add_ambiguity(
            "无法精确执行排除条件「"
            + "、".join(unknown_exclusions)
            + "」：当前缺少细分行业/成分股/名称数据，未静默忽略。"
        )
        add_action(
            _ask_action(
                "stock_metadata",
                ["name", "industry"],
                "排除条件需要更细行业/名称数据或明确股票代码。",
                required=False,
                extra="可提供需排除的具体股票代码。",
            )
        )
    if not (
        executable_industries
        or finer_industries
        or executable_excluded
        or finer_excluded
        or conflict_industries
        or positive_themes
        or excluded_themes
        or unknown_exclusions
    ):
        add_limitation("未识别到可执行的行业筛选条件，默认使用现有股票池。")

    # ------------------------------------------------------------------
    # 显式数值阈值与价值/质量/规模/流动性偏好
    # ------------------------------------------------------------------
    metric_filters = _merge_metric_filters(raw_text, constraints)
    for item in metric_filters:
        field = item["field"]
        group = item["group"]
        available = has_valuation if group == "valuation" else has_fundamentals
        conditions.append(
            ScreeningCondition(
                field=field,
                operator=item["operator"],
                value=item["value"],
                executable=available,
                rationale=(
                    f"用户明确给出 {item['label']}；"
                    + ("使用 as_of 前快照/ask 数据执行。" if available else "当前快照缺少对应数据。")
                ),
            )
        )

    lower_text = raw_text.lower()
    method_text = " ".join(
        item
        for item in (
            intent.selection_method if intent else None,
            getattr(request, "strategy_template", None) if request is not None else None,
        )
        if item
    ).lower()
    value_requested = (
        any(token in method_text for token in ("价值", "低估"))
        or any(
            token in raw_text
            for token in ("价值", "低估", "低估值", "估值", "市盈率", "市净率")
        )
        or bool(re.search(r"(?<![a-z])(?:pe|pb)(?![a-z])", lower_text))
        or any(item["group"] == "valuation" for item in metric_filters)
    )
    quality_requested = (
        any(token in method_text for token in ("质量", "成长", "盈利"))
        or any(
            token in raw_text
            for token in ("质量", "成长", "盈利", "ROE", "roe", "净资产收益率", "净利润", "营收", "毛利率", "负债率")
        )
        or any(item["group"] == "fundamental" for item in metric_filters)
    )
    if value_requested and not has_valuation:
        add_limitation(
            "用户要求价值/估值选股，但快照缺少估值数据；当前只能用价格因子，"
            "需通过 ask 补充 valuation 数据。"
        )
        conditions.append(
            ScreeningCondition(
                field="valuation",
                operator="exists",
                value=True,
                executable=False,
                rationale="价值因子/估值条件需要 as_of 前估值数据。",
            )
        )
        add_action(
            _ask_action(
                "valuation",
                ["pe_ttm", "pb", "ps_ttm", "total_mv"],
                "用户要求价值/估值筛选，当前快照没有 as_of 前估值数据。",
            )
        )
    elif value_requested and not any(
        item["group"] == "valuation" for item in metric_filters
    ):
        add_limitation(
            "价值偏好通过价值因子（EP/BP）倾斜实现，未设估值硬阈值；"
            "如需硬筛选请给出 PE/PB 阈值。"
        )
    if quality_requested and not has_fundamentals:
        add_limitation(
            "用户要求质量/成长选股，但快照缺少财务指标；当前只能用价格因子，"
            "需通过 ask 补充 fundamentals 数据。"
        )
        conditions.append(
            ScreeningCondition(
                field="fundamentals",
                operator="exists",
                value=True,
                executable=False,
                rationale="质量/成长因子需要 as_of 前财务指标。",
            )
        )
        add_action(
            _ask_action(
                "fundamentals",
                ["roe", "net_profit_growth", "debt_ratio"],
                "用户要求质量/成长选股，当前快照缺少 as_of 前财务指标。",
            )
        )
    elif quality_requested and not any(
        item["group"] == "fundamental" for item in metric_filters
    ):
        add_limitation(
            "质量/成长偏好通过 ROE/利润增长因子倾斜实现，未设财务硬阈值；"
            "如需硬筛选请给出 ROE 等阈值。"
        )

    size_requested = any(
        token in raw_text
        for token in ("小盘", "小市值", "大盘", "大市值", "流通市值", "总市值", "市值")
    )
    if size_requested and not has_market_cap:
        add_limitation(
            "用户提及市值/规模偏好，但快照缺少 as_of 前总市值/流通市值；"
            "未将小盘/大盘偷偷当作价格波动或价格水平。"
        )
        conditions.append(
            ScreeningCondition(
                field="market_cap",
                operator="exists",
                value=True,
                executable=False,
                rationale="规模筛选需要 as_of 前市值数据。",
            )
        )
        add_action(
            _ask_action(
                "valuation",
                ["total_mv", "ps_ttm"],
                "规模/市值偏好需要 as_of 前市值数据。",
            )
        )
    elif size_requested and any(token in raw_text for token in ("大盘", "大市值")):
        add_limitation(
            "当前价值/规模因子库只提供小市值倾斜，未提供大市值因子；"
            "大盘偏好未转为因子倾斜，仅作为风格说明。"
        )

    liquidity_requested = any(
        token in raw_text for token in ("流动性", "成交额", "换手率", "成交量", "成交金额")
    )
    if liquidity_requested:
        add_limitation(
            "当前行情为前复权收盘价，缺少成交量/成交额/换手率，无法执行流动性或交易成本筛选；"
            "不能用价格波动偷偷替代。"
        )
        conditions.append(
            ScreeningCondition(
                field="liquidity",
                operator="exists",
                value=True,
                executable=False,
                rationale="流动性筛选需要成交量/成交额/换手率数据。",
            )
        )
        add_action(
            _ask_action(
                "price_history",
                ["trade_date", "close", "volume", "amount"],
                "流动性条件需要成交量/成交额字段。",
                required=False,
                extra="当前数据适配器仅返回前复权收盘价，需扩展数据源后才能执行。",
            )
        )

    # ------------------------------------------------------------------
    # 排除 ST / 单票上限 / 持有数量
    # ------------------------------------------------------------------
    exclude_st = bool(constraints.get("exclude_st")) or bool(
        _ST_EXCLUSION_PATTERN.search(lower_text)
    )
    st_ready = bool(universe) and all(
        ("is_st" in metadata_map.get(symbol, {}))
        or ("name" in metadata_map.get(symbol, {}))
        for symbol in universe
    )
    if exclude_st:
        derived_from_name = any(
            "is_st" not in metadata_map.get(symbol, {}) for symbol in universe
        )
        conditions.append(
            ScreeningCondition(
                field="is_st",
                operator="eq",
                value=False,
                executable=st_ready,
                rationale=(
                    "按快照股票元数据中的 is_st 或名称 ST/*ST 标记排除；"
                    "属于快照元数据口径，不是逐日历史状态。"
                    if st_ready
                    else "当前快照没有完整历史 ST/*ST 状态或名称，需股票元数据后才能执行。"
                ),
            )
        )
        if not st_ready:
            add_limitation("缺少历史 ST/*ST 标记或股票名称，无法执行排除 ST 条件。")
            add_action(
                _ask_action(
                    "stock_metadata",
                    ["name", "industry", "listing_date", "is_st"],
                    "排除 ST 需要股票名称/状态元数据。",
                )
            )
        elif derived_from_name:
            add_limitation(
                "ST 状态由快照股票名称中的 ST/*ST 标记推断，属于快照时点元数据，"
                "不是逐日历史状态。"
            )

    target_holding_count = constraints.get("target_holding_count")
    excluded_set = set(excluded_symbols)
    eligible_universe_size = len([s for s in universe if s not in excluded_set])
    if target_holding_count is None:
        capital = (
            intent.available_capital
            if intent is not None and intent.available_capital is not None
            else getattr(request, "available_capital", None)
        )
        target_holding_count = _default_holding_count(capital, eligible_universe_size)
        if target_holding_count <= 0:
            target_holding_count = None
    else:
        target_holding_count = max(1, min(30, int(target_holding_count)))
    max_stock_weight = constraints.get("max_stock_weight")
    if max_stock_weight is None and request is not None:
        max_stock_weight = getattr(request, "max_stock_weight", None)
    if max_stock_weight is not None:
        max_stock_weight = max(0.001, min(1.0, float(max_stock_weight)))
        conditions.append(
            ScreeningCondition(
                field="max_stock_weight",
                operator="lte",
                value=max_stock_weight,
                executable=True,
                rationale="组合构建时强制单票权重上限。",
            )
        )

    max_volatility = constraints.get("max_volatility")
    if max_volatility is not None:
        try:
            volatility_cap = max(0.001, min(2.0, float(max_volatility)))
        except (TypeError, ValueError):
            volatility_cap = None
        if volatility_cap is not None:
            conditions.append(
                ScreeningCondition(
                    field="volatility_60d",
                    operator="lte",
                    value=volatility_cap,
                    executable=True,
                    rationale=(
                        "用户给出的年化波动容忍转换为单票60日年化波动上限；"
                        "组合层面年化波动由风险审查复核，两者口径不同。"
                    ),
                )
            )
            add_limitation(
                "波动容忍按单票60日年化波动上限进入筛选；组合层面年化波动仍需风险审查复核，"
                "单票波动上限不等于组合波动上限。"
            )
    max_drawdown = constraints.get("max_drawdown")
    if max_drawdown is not None:
        try:
            drawdown_cap = max(0.0, min(1.0, float(max_drawdown)))
        except (TypeError, ValueError):
            drawdown_cap = None
        if drawdown_cap is not None:
            conditions.append(
                ScreeningCondition(
                    field="max_drawdown_90d",
                    operator="gte",
                    value=round(-drawdown_cap, 10),
                    executable=True,
                    rationale="用户给出的最大回撤容忍转换为90日最大回撤下限（回撤为负值）。",
                )
            )
            add_limitation(
                "回撤容忍按单票90日最大回撤（负值）不低于 -"
                f"{drawdown_cap:.2%} 进入筛选；组合层面回撤由风险审查复核。"
            )
    if (
        (intent and intent.volatility_tolerance)
        or any(token in raw_text for token in ("低波", "波动", "回撤"))
    ) and max_volatility is None and max_drawdown is None:
        add_limitation(
            "低波动/回撤偏好通过低波动、回撤和风险调整收益因子倾斜实现，未设单票硬阈值；"
            "组合年化波动与最大回撤由风险审查和运行时候选指标复核。"
        )

    # ------------------------------------------------------------------
    # 基准指数与通用数据限制
    # ------------------------------------------------------------------
    benchmark_code = snapshot.benchmark_index_code
    benchmark_name = snapshot.benchmark_index_name or benchmark_code or "中证500"
    benchmark_ready = bool(benchmark_code and snapshot.benchmark_index_prices)
    if benchmark_ready:
        if snapshot.benchmark_index_is_default:
            add_limitation(
                f"基准指数使用默认{benchmark_name}（{benchmark_code}），非基金跟踪指数或用户指定指数。"
            )
    else:
        add_limitation(
            "快照缺少基准指数行情，无法评估相对基准收益。"
        )
        add_action(
            _ask_action(
                "benchmark_index",
                ["trade_date", "close"],
                "缺少基准指数行情，无法比较相对基准收益。",
                symbols=benchmark_code or "000905",
            )
        )

    add_limitation(
        "因子挖掘主窗口为最近 lookback_trading_days 个交易日（默认90日），"
        "短窗口 IC 只能说明样本内关系，不代表未来有效。"
    )
    add_limitation(
        "当前行情为前复权收盘价，缺少成交量/换手率时无法计算流动性/交易成本因子。"
    )
    add_limitation(
        "快照通常不含历史 ST/*ST、停牌、涨跌停封板与次新股标记，"
        "因此无法执行这些可交易性硬过滤；本系统也不生成实盘调仓清单。"
    )
    add_limitation(
        "行业分类为证监会门类且通常缺少 as_of 前总市值，"
        "因子组合未做严格的行业/市值中性化；因子暴露只作为当前股票池内的相对描述。"
    )

    return StockSelectionPlan(
        intent_summary=intent.summary if intent else "",
        candidate_universe=universe,
        conditions=conditions,
        target_holding_count=target_holding_count,
        max_stock_weight=max_stock_weight,
        available_fields=available_fields,
        ambiguities=ambiguities,
        data_limitations=data_limitations,
        fallback_actions=fallback_actions,
    )
