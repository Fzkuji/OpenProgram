"""A memory with known answers, for judging how well a search finds them.

``TOPICS`` holds invented paragraphs in English, in Chinese and in Chinese with
English words and no spaces between them, as people write them. ``ASKED`` are
messages with the paragraphs that answer them, ``UNRELATED`` messages nothing
in the memory is about. A paragraph is named by its block ID.
"""
from __future__ import annotations

from pathlib import Path

TOPICS: dict[str, dict[str, str]] = {
    "projects/atlas/billing.md": {
        "atlas-db": "Atlas billing moves to Postgres 17 and deploys to the Frankfurt region in March.",
        "atlas-retry": "A failed invoice is retried three times, one hour apart, and then goes to the support queue.",
        "atlas-round": "Amounts are rounded per line item and never on the total, because the auditors asked for it.",
        "atlas-owner": "Mira owns the billing service; Jonas reviews every change to the ledger.",
    },
    "projects/atlas/web.md": {
        "atlas-side": "The sidebar of the Atlas dashboard collapses to icons below 900 pixels.",
        "atlas-font": "Headings use Inter Tight, body text uses the system font of each platform.",
        "atlas-csrf": "The login form failed in Safari because the CSRF cookie was set without SameSite.",
        "atlas-build": "The web build must finish within four minutes, or the pipeline is stopped.",
    },
    "projects/kite/engine.md": {
        "kite-lock": "The Kite scheduler deadlocked when two workers released the same lease; leases now carry a generation number.",
        "kite-cache": "ResponseCache keeps the last 200 answers in memory and writes nothing to disk.",
        "kite-port": "The staging server of Kite listens on port 8443, production on 443.",
        "kite-log": "Kite writes one log file per day and deletes those older than two weeks.",
    },
    "projects/kite/release.md": {
        "kite-tag": "A release of Kite is tagged on Thursday; nothing ships on a Friday.",
        "kite-sign": "The macOS package is signed with the team certificate that expires in November.",
        "kite-roll": "Rolling back means installing the previous package; the database schema is never downgraded.",
    },
    "projects/heron/data.md": {
        "heron-dedupe": "Heron removes duplicate sensor rows by device and minute before it computes averages.",
        "heron-parquet": "Raw readings are stored as Parquet, one file per device and day.",
        "heron-gap": "A gap longer than ten minutes is shown as a break in the chart, never as a straight line.",
        "heron-unit": "Pressure is stored in pascal and shown in hectopascal.",
    },
    "people/family.md": {
        "sister": "My sister Lena lives in Lisbon and works as a structural engineer.",
        "mother": "Mother is allergic to penicillin and to hazelnuts.",
        "cousin": "Cousin Theo gets married in Porto on the second Saturday of June.",
    },
    "people/colleagues.md": {
        "mira": "Mira prefers short written updates over meetings and answers late in the evening.",
        "jonas": "Jonas is on parental leave until the end of August.",
        "priya": "Priya wrote the original parser and is the person to ask about grammar edge cases.",
    },
    "life/health.md": {
        "knee": "The knee hurts after running more than eight kilometres on asphalt; the forest path is fine.",
        "dentist": "The dentist is Dr. Albers in the station building; the next check is in October.",
        "sleep": "Coffee after three in the afternoon ruins the night.",
    },
    "life/travel.md": {
        "seat": "On long flights an aisle seat near the back is preferred.",
        "visa": "The visa for Japan was approved and is valid for ninety days.",
        "bag": "The grey suitcase has a broken wheel; the blue one fits the cabin.",
    },
    "life/kitchen.md": {
        "bread": "The rye bread needs 72 percent water and eighteen hours in the fridge.",
        "knife": "The knives are sharpened on a 3000 grit stone every second month.",
        "curry": "The curry is made with coconut milk and without onions, because Lena cannot eat them.",
    },
    "tools/editor.md": {
        "indent": "Python files are indented with four spaces, TypeScript files with two.",
        "theme": "The editor uses the light theme in the morning and the dark one after sunset.",
        "pnpm": "Every JavaScript project uses pnpm; yarn broke the lockfile twice.",
    },
    "tools/shell.md": {
        "zsh": "The shell is zsh with a prompt that shows only the folder and the branch.",
        "tmux": "A tmux session called main stays open on the desktop machine.",
        "backup": "The nightly backup runs at two and goes to the disk in the basement.",
    },
    "research/reading.md": {
        "paper-moe": "The mixture of experts paper routes each token to two of eight experts and saves half of the compute.",
        "paper-long": "Long contexts are read best at the beginning and at the end; the middle is often missed.",
        "paper-eval": "The benchmark counts a task as solved only when all hidden tests pass.",
    },
    "work/meetings.md": {
        "standup": "The standup is at half past nine and takes at most ten minutes.",
        "review": "The weekly report goes to the whole team on Friday before noon.",
        "budget": "The travel budget for this year is used up; trips need approval from finance.",
    },
    "项目/青鸟/后端.md": {
        "qn-db": "青鸟的数据库从MySQL迁移到PostgreSQL，迁移脚本放在仓库的ops目录。",
        "qn-queue": "消息队列用Redis实现，消费失败的任务十分钟后重试，最多五次。",
        "qn-timeout": "支付接口的超时设为八秒，超过以后不自动重试，由用户自己再点一次。",
        "qn-owner": "后端由陈澄负责，发布前必须经过林越复核。",
        "qn-cache": "用户资料缓存一小时，修改头像以后立即清除缓存。",
    },
    "项目/青鸟/前端.md": {
        "qn-side": "侧边栏在窄屏上收起成图标，宽度低于900像素时触发。",
        "qn-color": "主色是深绿色，按钮的圆角统一为八像素。",
        "qn-i18n": "界面文字先写中文，再由翻译组补英文和日文。",
        "qn-scroll": "长列表使用虚拟滚动，一次只渲染看得见的五十行。",
    },
    "项目/灯塔/部署.md": {
        "dt-host": "灯塔部署在上海机房的两台服务器上，备用机器在成都。",
        "dt-cert": "HTTPS证书每九十天自动更新，更新失败会发邮件给值班的人。",
        "dt-window": "数据库升级只能在周二凌晨两点到四点之间进行。",
        "dt-log": "日志保留三十天，之后压缩存到对象存储。",
    },
    "项目/灯塔/模型.md": {
        "dt-gpu": "训练用四张A100显卡，一轮大约需要十一个小时。",
        "dt-quant": "推理使用int8量化，精度下降不到百分之一。",
        "dt-data": "训练数据去掉了重复的样本，剩下大约两百万条。",
    },
    "生活/家里.md": {
        "dog": "狗在楼梯上摔伤了脖子，兽医建议两周内不要跑跳。",
        "wifi": "家里的路由器放在书房，客厅信号弱，加了一个中继器。",
        "rent": "房租每个月五号之前转给房东，押金是两个月。",
        "plant": "阳台上的薄荷每天浇水，仙人掌两周浇一次。",
    },
    "生活/饮食.md": {
        "spicy": "爸爸不能吃辣，做菜时辣椒单独放。",
        "tea": "早上喝绿茶，下午以后不喝咖啡，否则睡不着。",
        "noodle": "最喜欢的面馆在学校北门，牛肉面加香菜。",
    },
    "生活/旅行.md": {
        "kyoto": "去京都的机票订在四月三号，住在车站附近的旅馆。",
        "hike": "爬山时左边膝盖会疼，需要带登山杖。",
        "camera": "旅行只带一台相机和35毫米的定焦镜头。",
    },
    "工作/习惯.md": {
        "commit": "提交说明用英文写，正文说明为什么这样改。",
        "answer": "回答要先给结论，再给理由，不要用比喻。",
        "test": "修复缺陷之前先写一个能重现问题的测试。",
        "table": "对比几个方案时用表格，列出代价和收益。",
    },
    "工作/同事.md": {
        "chen": "陈澄习惯晚上工作，紧急的事情直接打电话。",
        "lin": "林越下个月去柏林出差，回来以后开始带新人。",
        "zhao": "赵敏负责和客户沟通，合同都由她保管。",
    },
    "研究/笔记.md": {
        "attn": "注意力机制的计算量随长度平方增长，所以长文本要分段处理。",
        "rag": "检索增强生成先用BM25找候选，再用向量模型重新排序。",
        "seed": "每个实验跑三个随机种子，只报告平均值和方差。",
    },
}

#: A message, and the paragraphs that answer it.
ASKED: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("which database does the Atlas billing service use", ("atlas-db",)),
    ("what do we do when an invoice fails", ("atlas-retry",)),
    ("how are the amounts rounded in the invoices", ("atlas-round",)),
    ("who should I ask to review a change to the ledger", ("atlas-owner",)),
    ("why was it that the login did not work in Safari", ("atlas-csrf",)),
    ("on what port is the staging server for Kite", ("kite-port",)),
    ("how long do we keep the log files of Kite", ("kite-log",)),
    ("what was the reason for the deadlock in the scheduler", ("kite-lock",)),
    ("does the response cache write to the disk", ("kite-cache",)),
    ("can you look at ResponseCache and tell me how it works", ("kite-cache",)),
    ("on which day of the week is a release tagged", ("kite-tag",)),
    ("how do I go back to the previous package", ("kite-roll",)),
    ("how does Heron deal with duplicate rows from a sensor", ("heron-dedupe",)),
    ("what is the unit of the pressure that is stored", ("heron-unit",)),
    ("where does my sister live and what does she do", ("sister",)),
    ("is there something that mother is allergic to", ("mother",)),
    ("when is the wedding of Theo, is he getting married in June", ("cousin",)),
    ("until when is Jonas on leave", ("jonas",)),
    ("who can I ask about the grammar of the parser", ("priya",)),
    ("does running on asphalt hurt the knee", ("knee",)),
    ("book me an aisle seat for the flight", ("seat",)),
    ("how much water goes into the rye bread", ("bread",)),
    ("why is there no onion in the curry for Lena", ("curry",)),
    ("how many spaces for the indentation of a TypeScript file", ("indent",)),
    ("should I install this with yarn or with pnpm", ("pnpm",)),
    ("at what time does the backup run in the night", ("backup",)),
    ("what does the paper about the mixture of experts say", ("paper-moe",)),
    ("when do I have to send the weekly report to the team", ("review",)),
    ("is there any budget left for the travel this year", ("budget",)),
    ("青鸟的数据库现在用的是什么", ("qn-db",)),
    ("帮我看一下PostgreSQL的迁移脚本在哪里", ("qn-db",)),
    ("消息队列是用Redis做的吗", ("qn-queue",)),
    ("支付接口超时以后会不会自动重试", ("qn-timeout",)),
    ("发布之前要找谁复核", ("qn-owner",)),
    ("用户改了头像为什么还显示旧的缓存", ("qn-cache",)),
    ("侧边栏在窄屏上应该怎么显示", ("qn-side",)),
    ("按钮的圆角是多少像素", ("qn-color",)),
    ("虚拟滚动一次渲染多少行", ("qn-scroll",)),
    ("灯塔部署在哪个机房", ("dt-host",)),
    ("HTTPS证书多久更新一次", ("dt-cert",)),
    ("什么时候可以做数据库升级", ("dt-window",)),
    ("灯塔的日志要保留几天", ("dt-log",)),
    ("训练一轮A100要多长时间", ("dt-gpu",)),
    ("用int8量化以后精度会下降多少", ("dt-quant",)),
    ("狗的脖子现在怎么样，兽医怎么说", ("dog",)),
    ("客厅的信号为什么不好", ("wifi",)),
    ("房租要在几号之前交给房东", ("rent",)),
    ("仙人掌多久浇一次水", ("plant",)),
    ("给爸爸做菜能不能放辣椒", ("spicy",)),
    ("去京都的机票是哪一天", ("kyoto",)),
    ("爬山的时候膝盖疼怎么办", ("hike",)),
    ("提交说明应该用中文还是英文写", ("commit",)),
    ("帮我修复这个缺陷，先写测试", ("test",)),
    ("对比一下这几个方案的代价", ("table",)),
    ("陈澄的电话什么时候可以打", ("chen",)),
    ("林越什么时候去柏林出差", ("lin",)),
    ("合同在谁那里保管", ("zhao",)),
    ("为什么长文本的注意力计算量这么大", ("attn",)),
    ("用BM25检索以后还要不要重新排序", ("rag",)),
    ("实验要跑几个随机种子", ("seed",)),
)

#: Messages the memory holds nothing about.
UNRELATED: tuple[str, ...] = (
    "what is the weather going to be like for the rest of the week",
    "can you tell me how to do this, it is not what I want",
    "write a poem about the sea",
    "translate this sentence to French please",
    "how many moons does Saturn have",
    "make the font of the title a bit larger and center it",
    "帮我写一首关于大海的诗",
    "土星有多少颗卫星",
    "你觉得这个怎么样，还有没有更好的办法",
    "把这句话翻译成法语",
    "今天的天气怎么样",
    "解释一下量子纠缠是什么意思",
)


def write(root: Path) -> None:
    """The memory as Topic files under ``root``."""
    for name, paragraphs in TOPICS.items():
        path = root / "topics" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        title = path.stem.capitalize()
        body = "\n\n".join(f"{text} ^{key}" for key, text in paragraphs.items())
        path.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")


def judge(root: Path) -> dict[str, float]:
    """How a search and the automatic recall answer: shares of the messages, 0 to 1.

    ``first``: an answer stands first; ``five``: among the first five;
    ``rank``: the mean of 1/place; ``recalled``: automatic recall shows it;
    ``extra``: paragraphs recall shows beside the answers, per message;
    ``silent``: unrelated messages recall shows nothing for.
    """
    from openprogram.state.memory.local_backend import relevant
    from openprogram.state.memory.retrieval import inspect

    first = five = recalled = extra = 0
    rank = 0.0
    for message, answers in ASKED:
        hits = inspect.search(root, message, top_k=10)["results"]
        places = [at for at, hit in enumerate(hits, 1) if hit["event_id"] in answers]
        if places:
            first += places[0] == 1
            five += places[0] <= 5
            rank += 1 / places[0]
        shown = [hit["event_id"] for hit in relevant(hits)[:5]]
        recalled += any(answer in shown for answer in answers)
        extra += len([one for one in shown if one not in answers])
    silent = sum(not relevant(inspect.search(root, message, top_k=10)["results"]) for message in UNRELATED)
    asked = len(ASKED)
    return {"first": first / asked, "five": five / asked, "rank": rank / asked, "recalled": recalled / asked,
            "extra": extra / asked, "silent": silent / len(UNRELATED)}
