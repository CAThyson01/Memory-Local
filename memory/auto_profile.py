"""Opt-in local extraction from newly captured, first-person web turns."""
from datetime import datetime, timezone
import json
import re


# Match a complete declaration, never arbitrary text following "remember".
_USE = r"(?:记住[，,：\s]*)?(?:我(?:平时|经常|一般|主要|通常|习惯|默认|常|现在(?:改用|用)))(?:使用|用)(?:的是)?|I (?:usually |primarily |now )?use "
_RULES = (
    ("操作系统", _USE + r"|我的操作系统是|my OS is ",
     r"Windows(?: 1[01])?|macOS|Linux|Ubuntu|Debian",
     ["终端", "命令行", "安装", "系统", "terminal", "install", "shell", "path"]),
    ("编程语言", _USE + r"|我(?:平时)?写代码(?:主要|一般|常)?用|我的(?:开发|编程)语言是|my (?:main )?programming language is ",
     r"Python|C\+\+|Java|Go|TypeScript|JavaScript|Rust|Kotlin|Swift|C#",
     ["写代码", "编程", "脚本", "代码示例", "code", "programming", "script"]),
    ("常用工具", _USE + r"|我(?:平时)?(?:开发|终端|编辑器)(?:主要|一般|常)?用",
     r"PowerShell|Bash|Zsh|VS Code|Cursor|Neovim|Vim|Git|Docker|Conda|pnpm|uv",
     ["终端", "编辑器", "命令行", "环境", "工具", "terminal", "editor", "shell", "tool"]),
    ("回复语言", r"(?:以后|请)?(?:统一|默认)?(?:我(?:偏好|喜欢)(?:使用|用)?|用)",
     r"中文|简体中文|繁体中文|英文|英语|日语", []),
    ("回复风格", r"(?:以后|请)?(?:我(?:偏好|喜欢)|回复(?:尽量|请)?)",
     r"简洁|简短|详细|精简|分点|先给结论|先说结论|大白话|说大白话|直接给结论|直接给代码", []),
    ("称呼", r"(?:请|以后|以后请)叫我|(?:please )?call me ",
     r"[一-鿿]{2,6}|[A-Za-z]{2,20}", ["称呼", "名字", "邮件署名", "name", "signature"]),
)


def _preference(body):
    if len(body) > 120:
        return
    text = body.strip()
    if re.search(r"[?？]|如果|假[如设]|也许|可能|\b(?:if|maybe|might)\b", text, re.I):
        return
    correction = re.match(
        r"(?:更正|纠正一下|修正|更新|其实|以后改用|现在改用|改一下|correction|update|actually)[，,：:\s]+",
        text, re.I)
    if correction:
        text = text[correction.end():]
    if re.fullmatch(r"我(?:喜欢|偏好)(?:回答|回复)?先(?:说|给)结论[，,](?:然后)?再(?:解释|说明)原因[。！!]?", text):
        return "回复风格", "先给结论，再说明原因", [], bool(correction)
    if re.fullmatch(r"(?:以后|请)?(?:别用黑话[，,]?)?(?:用|说)大白话(?:回复|回答|沟通)?[。！!]?", text):
        return "回复风格", "说大白话，不用黑话", [], bool(correction)
    for name, prefix, values, triggers in _RULES:
        suffix = r"(?:的?(?:回答|回复))?" if name.startswith("回复") else ""
        if name == "回复语言" and re.match(r"^(?:以后|请)?(?:统一|默认)?用", text) and not re.search(r"(?:回答|回复)[。.!！]?$", text):
            continue
        match = re.fullmatch(fr"(?:{prefix})[ ]*({values}){suffix}[。.!！]?", text, re.I)
        if match:
            value = match[1]
            if name == "称呼" and re.search(
                    r"密码|账号|令牌|密钥|口令|不要|别叫|暂时|今天|这次|起床|起来|出门|吃饭|"
                    r"password|token|secret|^(?:later|now|back|tomorrow|today|tonight|again|please)$",
                    value, re.I):
                return
            return name, value, triggers, bool(correction)
    match = re.fullmatch(
        r"(?:I prefer|Please keep|Keep) (concise|short|brief|direct|detailed|English|Chinese) (?:replies|answers|responses)[.!]?",
        text, re.I)
    if match:
        name = "回复语言" if match[1].lower() in ("english", "chinese") else "回复风格"
        return name, match[1], [], bool(correction)
    match = re.fullmatch(r"(?:Please )?reply in (English|Chinese)[.!]?", text, re.I)
    if match:
        return "回复语言", match[1], [], bool(correction)


def maintain(db, project, mid, body):
    """Called once for each *new* eligible turn inside the capture transaction."""
    candidate = _preference(body)
    if not candidate:
        return
    name, value, triggers, correction = candidate
    old = db.execute("""SELECT p.value,o.mid FROM profile_entries p
                        LEFT JOIN profile_origins o USING(project,name)
                        WHERE p.project=? AND p.name=?""", (project, name)).fetchone()
    if old and (not old["mid"] or not correction or old["value"].casefold() == value.casefold()):
        return
    db.execute("""INSERT OR REPLACE INTO profile_entries
                  (project,name,value,triggers,updated_at,expires_at) VALUES(?,?,?,?,?,NULL)""",
               (project, name, value, json.dumps(triggers), datetime.now(timezone.utc).isoformat()))
    db.execute("INSERT OR REPLACE INTO profile_origins(project,name,mid) VALUES(?,?,?)",
               (project, name, mid))
