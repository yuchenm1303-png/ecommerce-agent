"""Turn raw failure text into a user-facing explanation.

Workers and exceptions produce precise but internal messages (search terms,
DOM excerpts, OS error numbers). Shown verbatim, the same root cause looks like
a brand-new bug every time. This catalog maps raw text onto a small set of
categories, each with a plain cause and a concrete next step. The raw text is
always preserved for the details pane, logs and diagnostic bundles.

This is presentation-only pattern matching over error text; it never
interprets product data and never changes control flow.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ClassifiedError:
    category: str
    title: str
    cause: str
    action: str
    raw: str

    def summary(self) -> str:
        return f"{self.title}\n\n可能原因：{self.cause}\n\n建议操作：{self.action}"


@dataclass(frozen=True)
class _Rule:
    category: str
    title: str
    cause: str
    action: str
    patterns: tuple[str, ...]
    requires: tuple[str, ...] = ()

    def matches(self, text: str) -> bool:
        if self.requires and not any(re.search(p, text, re.I) for p in self.requires):
            return False
        return any(re.search(p, text, re.I) for p in self.patterns)


# Order matters: the first matching rule wins, so specific rules come first.
_RULES: tuple[_Rule, ...] = (
    _Rule(
        category="install_locked",
        title="安装或更新时文件被占用",
        cause="旧版本目录里还有程序在运行，最常见的是本软件启动的 Edge 浏览器仍在后台，或杀毒软件正在扫描。",
        action="关闭本软件和所有 Edge 窗口（必要时在任务管理器中结束 msedge.exe），再重新运行安装程序；仍失败请重启电脑后安装。",
        patterns=(
            r"failed to remove existing application directory",
            r"velopack",
            r"no module named 'velopack",
        ),
    ),
    _Rule(
        category="page_translated",
        title="Makro 页面被浏览器翻译了",
        cause="Edge 自动把 Makro 英文页面翻译成了中文，自动化依赖原始英文页面结构，因此无法识别当前步骤。",
        action="在 Makro 浏览器地址栏点击翻译图标，选择“始终不翻译此网站”（或显示原文），刷新页面后重试。",
        requires=(r"makro",),
        # Only phrases produced by machine translation of the Makro portal.
        # Our own messages say “选择品牌”/“选择垂直领域”, so those are excluded.
        patterns=(
            r"主页\\?n?\s*列表",
            r"选择垂直方向",
            r"添加新商品",
            r"我的商品列表",
            r"添加单个列表项",
        ),
    ),
    _Rule(
        category="file_access",
        title="文件被其他程序占用或没有访问权限",
        cause="文件正被其他程序使用（常见：杀毒软件实时扫描、同步盘、另一个本软件窗口），或当前账户没有写入权限。",
        action="稍等几秒后重试；若反复出现，请把本软件的数据目录加入杀毒软件白名单，并确认只开了一个本软件窗口。",
        patterns=(
            r"os error 5\b",
            r"winerror 5\b",
            r"winerror 32\b",
            r"permissionerror",
            r"拒绝访问",
            r"access is denied",
            r"being used by another process",
        ),
    ),
    _Rule(
        category="disk_full",
        title="磁盘空间不足",
        cause="系统盘可用空间不足，无法写入日志、截图或商品资料。",
        action="清理 C 盘空间（至少保留 2 GB）后重试。",
        patterns=(r"no space left", r"winerror 112\b", r"磁盘空间不足", r"disk full"),
    ),
    _Rule(
        category="edge_missing",
        title="找不到 Microsoft Edge",
        cause="本软件通过 Microsoft Edge 操作 Makro 和供应商页面，但这台电脑上没有找到 Edge。",
        action="安装或修复 Microsoft Edge 后重新启动本软件。",
        patterns=(r"找不到 microsoft edge", r"msedge\.exe\b.*(not found|找不到)"),
    ),
    _Rule(
        category="browser_connection",
        title="无法连接本软件的专用浏览器",
        cause="专用 Edge 没有正常启动，或调试端口被其他程序占用（例如另一个开启了远程调试的浏览器或开发工具）。",
        action="关闭其他开启远程调试的浏览器或开发工具，关闭所有 Edge 窗口后重新启动本软件。",
        patterns=(
            r"\bcdp\b",
            r"remote-debugging",
            r"playwright attach",
            r"connect_over_cdp",
            r"automation generation",
            r"端口.*(占用|未就绪)",
            r"econnrefused 127\.0\.0\.1",
        ),
    ),
    _Rule(
        category="vertical_not_found",
        title="Makro 中没有找到匹配的商品类目",
        cause="AI 已识别出商品，但在 Makro 当前类目树和类目搜索结果里没有找到可以确认的类目；为避免整张表字段填错，流程主动停止。",
        action="在运行页“类目（可选）”输入框中手动填写一个 Makro 实际存在的类目（可参考报错详情里 observed live rows 列出的候选），然后重新运行。",
        patterns=(r"could not resolve a verified vertical",),
    ),
    _Rule(
        category="makro_login",
        title="Makro 需要登录或人工验证",
        cause="Makro 登录已过期，或页面出现了验证码/安全验证。",
        action="在 Makro 浏览器中手动完成登录或验证，回到“添加单个商品”页面后重试。",
        requires=(r"makro",),
        patterns=(r"captcha", r"\blogin\b", r"登录", r"sign in", r"人工验证"),
    ),
    _Rule(
        category="makro_page_state",
        title="Makro 页面状态与预期不符",
        cause="Makro 页面加载较慢、被弹窗遮挡，或页面结构发生了变化，自动化没能确认当前步骤。",
        action="在 Makro 浏览器中关闭弹窗，回到“添加单个商品”的初始页面后重试；如果同一商品反复出现，请导出诊断包反馈。",
        patterns=(
            r"makro step [123]",
            r"\bvertical\b",
            r"taxonomy",
            r"brand_step",
            r"选择品牌",
            r"step 2 状态",
            r"live schema",
            r"执行合同不一致",
        ),
    ),
    _Rule(
        category="ai_model_access",
        title="AI 模型没有调用权限",
        cause="API Key 有效，但当前 Base URL / 业务空间无权调用该模型。百炼业务空间 Key（sk-ws- 开头）必须搭配业务空间专属地址；也可能是该模型尚未在百炼开通。",
        action="打开“设置 → AI 服务”，把 Base URL 换成百炼“API Key”页面中的业务空间地址（https://ws-…maas.aliyuncs.com/compatible-mode/v1）；仍失败请在百炼模型广场开通该模型，或换用已开通的模型。",
        patterns=(
            r"accessdenied\.unpurchased",
            r"access to model denied",
            r"permissiondeniederror",
        ),
    ),
    _Rule(
        category="ai_config",
        title="AI 服务配置有问题",
        cause="AI API Key 未填写、已失效，或无法在这台电脑上解密。",
        action="打开“设置 → AI 服务”，重新填写并保存 API Key。",
        patterns=(
            r"api key",
            r"providerconfigurationerror",
            r"invalid_api_key",
            r"\b401\b",
            r"unauthorized",
        ),
    ),
    _Rule(
        category="ai_service",
        title="AI 服务暂时不可用",
        cause="AI 服务响应超时、限流或临时故障。",
        action="稍后重试；若频繁出现，检查网络是否稳定，或在设置中更换 AI 服务。",
        patterns=(
            r"wall-clock deadline",
            r"rate.?limit",
            r"\b429\b",
            r"overloaded",
            r"\b50[234]\b",
        ),
    ),
    _Rule(
        category="network",
        title="网络连接失败",
        cause="网络不稳定、代理/VPN 配置有问题，或目标网站暂时无法访问。",
        action="检查网络和代理/VPN 后重试。",
        patterns=(
            r"timed? ?out",
            r"connectionerror",
            r"connection (reset|refused|aborted)",
            r"getaddrinfo",
            r"name or service not known",
            r"ssl",
            r"proxyerror",
            r"网络",
        ),
    ),
    _Rule(
        category="input_missing",
        title="找不到需要的文件",
        cause="选择的资料、图片或上一步的结果文件已被移动或删除。",
        action="重新选择文件，或重新运行上一步后再继续。",
        patterns=(r"filenotfounderror", r"no such file", r"不存在"),
    ),
)

_UNKNOWN = _Rule(
    category="unknown",
    title="出现了未归类的错误",
    cause="这个错误还没有被归类。",
    action="请点击“详细信息”查看原始信息，或导出诊断包发给开发者。",
    patterns=(),
)


def classify_error(error: BaseException | str) -> ClassifiedError:
    if isinstance(error, BaseException):
        raw = f"{type(error).__name__}: {error}"
    else:
        raw = str(error or "")
    rule = next((item for item in _RULES if item.matches(raw)), _UNKNOWN)
    return ClassifiedError(
        category=rule.category,
        title=rule.title,
        cause=rule.cause,
        action=rule.action,
        raw=raw,
    )


def job_error_display(status: object, error: object) -> str:
    """Text for a one-line job-card error slot.

    Only FAILED jobs are classified; REVIEW/other reasons are instructions, not
    errors, and stay verbatim. Unknown errors also stay verbatim so the only
    available information is never hidden. The raw text remains in job details.
    """

    raw = str(error or "").strip()
    if not raw or str(status or "").strip().upper() != "FAILED":
        return raw
    classified = classify_error(raw)
    if classified.category == "unknown":
        return raw
    return f"{classified.title} · {classified.action}"


__all__ = ["ClassifiedError", "classify_error", "job_error_display"]
