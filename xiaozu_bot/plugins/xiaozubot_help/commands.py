"""每条命令的说明。

加新命令的时候往 COMMANDS 里补一条就行，*help 会自动带上，
不用再去改 help 的正文。

detail 尽量写清楚每个参数收什么值、默认是什么、有什么限制，
因为 *help 命令名 出来的就是这段。

不往这里写的：
- 超级用户专用的（那些是给管理员自己用的）
- 只对个别人开放的
- 已经下线的（蓝莓、轮盘那套）
- 注册了但没有处理函数的
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Cmd:
    """一条命令的说明"""

    usage: str  # 一行用法，比如 "*jwz 内容 [时长]"
    summary: str  # 命令列表里那一行的短说明
    detail: str  # *help 命令名 展开的正文
    category: str  # 归到哪个分类
    examples: tuple[str, ...] = ()
    constraints: str = ""  # 白名单群 / 冷却 / 依赖外部服务
    aliases: tuple[str, ...] = ()
    prefix: str = "*"  # 大部分是 *，戳一戳没有前缀


CATEGORIES: dict[str, str] = {
    "gd": "GD 关卡查询",
    "guess": "猜图",
    "fun": "娱乐杂项",
    "ai": "AI 聊天",
}


COMMANDS: dict[str, Cmd] = {
    # ---------------------------------------------------------------- gd
    "gdsearch": Cmd(
        usage="*gdsearch 关卡名或id",
        summary="基于GDDL的demon搜索",
        category="gd",
        detail=(
            "查本地收录的 demon 关卡（整合 GDDL、AREDL、NLW、Plat chart 等来源），渲染成图发出来。\n"
            "想搜非 demon 或没收录的关卡用 *gdfullsearch。\n"
            "输入纯数字会同时按 ID 和名称查，两边都命中就都显示。"
        ),
        examples=("*gdsearch Acu", "*gdsearch 61079355"),
    ),
    "gdfullsearch": Cmd(
        usage="*gdfullsearch 关键词 [-a] [-d 难度] [-u 难度]",
        summary="基于GD服务器的关卡搜索",
        category="gd",
        detail=(
            "直接从 GD 服务器搜关卡\n"
            "默认只搜索 rated 关卡\n"
            "-a　　　搜索全部关卡，包括unrate\n"
            "-d 难度　只搜 demon。写 1-5 或\n"
            "　　　　　easy / medium / hard / insane / extreme，\n"
            "　　　　　写 any 就是不限难度\n"
            "-u 难度　只搜非 demon。写 0-5 或\n"
            "　　　　　auto / easy / normal / hard / harder / insane\n"
            "-d 和 -u 不能同时使用（废话），每个开关只能写一次。\n"
            "一页列出 10 条：回复序号选中，翻页发 n/下一页 或 p/上一页，退出发 结束/取消。"
        ),
        examples=("*gdfullsearch bloodbath", "*gdfullsearch stereo -a -u 0"),
        constraints="2 分钟不操作自动结束搜索",
    ),
    "gdratings": Cmd(
        usage="*gdratings 关卡名或id [-s 排序] [-asc|-desc] [-v]",
        summary="查看 GDDL 上的评分详情",
        category="gd",
        detail=(
            "列出这关在 GDDL 上每个人提交的 tier 和 enjoyment，\n"
            "完全的vibe coding产物！\n"
            "-s 排序　tier / enj / date / progress / attempts / rr\n"
            "-asc / -desc　正序 / 倒序，不写就用接口自己的默认顺序，两个只能选一个\n"
            "-v　　　只看通关的人\n"
            "一页列出 10 条：翻页发 n/下一页 或 p/上一页，退出发 结束/取消。\n"
            "如果有多个关卡重名，会列出所有相关关卡的id，请使用id重新搜索"
        ),
        examples=("*gdratings Sky Mirage", "*gdratings 137369971 -s enj -asc"),
        constraints="2 分钟不操作自动结束搜索",
    ),
    "gdlink": Cmd("*gdlink", "配对 GD 设备", "私聊领取配对码，游戏填码后核对私聊提示，回复确认或拒绝。未收到提示可发 *gdlink 查看。", "gd", aliases=("gdbind", "gdpair")),
    "gdprofile": Cmd("*gdprofile [GD用户名/QQ号/@用户]", "查看个人主页", "不带参数查看本人主页。群内可见昵称、外观和成绩。检查本人设备同步状态请私聊 *gdprofiles。", "gd"),
    "gdprofiles": Cmd("*gdprofiles", "检查同步状态与管理设备", "私聊查看当前档案（✓）、设备和同步序号。保存后数据没更新，可再次查询序号是否增加。3 分钟内用 *gduse 行首编号 切换档案。", "gd"),
    "gduse": Cmd("*gduse 编号", "选择档案", "私聊 *gdprofiles 查看编号，再发 *gduse 编号，或 *gduse 0 切回本地导入档。", "gd"),
    "gdunlink": Cmd("*gdunlink 编号", "解绑设备", "私聊 *gdprofiles 查看设备行首编号，再发 *gdunlink 编号，核对后用 *gdunlink 确认。", "gd"),
    "gdimport": Cmd("*gdimport", "私聊导入 GD 存档", "QQ 好友私聊，阅读说明并同意后再发送 Windows 存档。", "gd"),
    "gdaccinfo": Cmd("*gdaccinfo", "核对当前档案与统计", "私聊核对当前档案来源和统计。本地档另有导入时间及公开对账结果。用 *gdprofile 查看个人主页图，账号或数据不对时用 *gdprofiles 检查同步状态。", "gd"),
    "gdb50": Cmd("*gdb50", "Demon 娱乐成绩单", "按 AREDL 名次和 GDDL Tier 取本人通关的旧版 35 关和 2.2 起 15 关。版本按 ID 估算，群内可见昵称和成绩。", "gd"),
    "gdprogress": Cmd(
        usage="*gdprogress [关卡名或ID]",
        summary="查看单关进度卡或近 7 日进度周报",
        category="gd",
        detail=(
            "二合一进度查询（私聊或群聊，作用于本人当前档案）：\n"
            "*gdprogress <关卡名或ID> — 生成单关进度卡（Normal PB、总次数、k88 破纪录曲线与多来源明细，本地档与同步档均可用）\n"
            "*gdprogress — 生成本人近 7 日进度周报（7 日增量、近期通关、Top 4 攻坚与破 PB 突破，同步档满 8 天基线后开放）"
        ),
        examples=("*gdprogress Bloodbath", "*gdprogress 10565740", "*gdprogress"),
    ),
    "gdconfig": Cmd(
        usage="*gdconfig [mode|hardest|hide|level|normal|completed|2p|help]",
        summary="设置个人主页展示偏好",
        category="gd",
        detail=(
            "私聊配置本人当前档案在 *gdprofile 中的 Hardest / Top 展示偏好：\n"
            "*gdconfig — 查看展示模式、Hardest 和生效中的关卡调整\n"
            "*gdconfig hide <on|off> — 隐藏或公开个人档案，隐藏后仍可按 GD 用户名查看公开资料\n"
            "*gdconfig mode <auto|classic|plat|both> — 设置展示模式\n"
            "*gdconfig hardest <关卡ID或关卡名> — 手动指定对应模式的 Hardest\n"
            "*gdconfig hardest classic auto / plat auto — 恢复单侧自动选择\n"
            "展示偏好仅保存在 Bot 本地。同步档案另支持以下操作：\n"
            "*gdconfig level <关卡> / normal <0-99|clear> <关卡>\n"
            "*gdconfig completed <exclude|restore> <关卡>\n"
            "*gdconfig 2p solo <关卡> 声明 Solo，*gdconfig 2p duo <关卡> 恢复 Duo\n"
            "选定后立即生效，反馈附撤销命令。下调已通关关卡的 PB 会同时取消通关。"
        ),
        examples=("*gdconfig", "*gdconfig mode both", "*gdconfig hardest Bloodbath"),
        constraints="仅限 QQ 好友私聊",
    ),
    "gdlogout": Cmd("*gdlogout", "删除本地导入档", "私聊确认后仅删除本地导入档。", "gd"),
    "gduser": Cmd(
        usage="*gduser 用户名",
        summary="查 GD 玩家资料",
        category="gd",
        detail=(
            "查一个 GD 玩家的star、moon、demon 数、creator point，\n"
            "以及 classic / platformer 各难度的通关数拆分。\n"
            "请输入游戏内用户名。"
        ),
        examples=("*gduser yeshengxiaozu",),
    ),
    "gdicon": Cmd(
        usage="*gdicon 用户名 [gamemode] [-a]",
        summary="看玩家的图标",
        category="gd",
        detail=(
            "把玩家某个 gamemode 的图标画出来，用的是他自己的图标 id 和配色。\n"
            "gamemode 可选：cube / ship / ball / ufo / wave / robot /\n"
            "spider / swing / jetpack，不写默认 cube。\n"
            "ufo 可以写 bird，wave 可以写 dart，中文也认（飞碟 / 秋千 之类）。\n"
            "加 -a 把九个 gamemode 拼成一张图发出来，不会刷屏。"
        ),
        examples=("*gdicon RobTop", "*gdicon RobTop ship", "*gdicon RobTop -a"),
    ),
    "gdsong": Cmd(
        usage="*gdsong 歌曲id",
        summary="查歌曲信息和使用情况",
        category="gd",
        detail=(
            "按 id 查一首歌的名字、作者，以及它在 GD 关卡里被用的次数。\n"
            "id 是关卡自定义歌曲的 Newgrounds 编号（数字），\n"
            "比如关卡用的是什么歌可以在 *gdsearch 的结果里看到。\n"
            "结果里的 usage 按稀有度和难度分列，可以看出这首歌主要被用在哪类关卡。\n"
            "查不到这首歌、或者这首歌没有 usage 数据时会少显示一部分，不会报错。"
        ),
        examples=("*gdsong 467339",),
    ),
    "gd随机推关": Cmd(
        usage="*gd随机推关 (最低)tier [最高tier] [最低enj] [最高enj] [-d 难度] [-u]",
        summary="按 tier / enjoyment / 难度 随机推一关",
        category="gd",
        detail=(
            "在指定条件里随机挑一关推给你。加 -u 排除档案中已通关的关卡。\n"
            "第 1 个是 tier 下限（1-39），必填；只给一个参数时视为上下界相同。\n"
            "第 2 个是 tier 上限\n"
            "第 3、4 个是 enjoyment 的下限和上限（0-10，可选）\n"
            "-d 难度　只推这个难度的关卡：1-5 或\n"
            "　　　　　easy / medium / hard / insane / extreme（不分大小写）\n"
        ),
        examples=(
            "*gd随机推关 20",
            "*gd随机推关 15 20",
            "*gd随机推关 15 20 7",
            "*gd随机推关 0 15 0 6",
            "*gd随机推关 15 20 -d extreme",
        ),
    ),
    "plat随机推关": Cmd(
        usage="*plat随机推关 [tier]",
        summary="按 Plat tier 随机推一关",
        category="gd",
        detail=(
            "从 Plat difficulty chart 里随机挑一关发图。\n"
            "不写 tier 就从全部关卡里随机，tier 可写 1-13。"
        ),
        examples=("*plat随机推关", "*plat随机推关 9"),
    ),
    "dailydemon": Cmd(
        usage="*dailydemon",
        summary="今日关卡，每天换一关",
        category="gd",
        detail=(
            "每天从 GDDL 挑一关推给大家，条件是\n"
            "tier 1-9、enjoyment 7 分以上、提交数 10 条以上，\n"
            "无人工干涉，每天更换，随到搞笑关别打我"
        ),
        examples=("*dailydemon",),
    ),
    "references": Cmd(
        usage="*references 表名 [页码]",
        summary="各难度表的参考线",
        category="gd",
        detail=(
            "看各个难度表每一档大概的参考线，使用官方提供或知名关卡。\n"
            "表名：gddl / nlw / lw / ids / hds / plat\n"
            "gddl 有 8 页（5 个 tier 一页），nlw 4 页，plat 2 页，其余 1 页。\n"
            "aredl 会实时变化无法提供固定参考线，建议直接 *gdsearch 查知名关的排名。"
        ),
        examples=("*references gddl 5", "*references nlw"),
    ),
    "gdsearchhelp": Cmd(
        usage="*gdsearchhelp",
        summary="gd 命令的简要说明",
        category="gd",
        detail="gdsearch 相关命令的简短说明，内容和 *help gdsearch 差不多。",
    ),
    # ---------------------------------------------------------------- guess
    "guess_start": Cmd(
        usage="*guess_start",
        summary="出题，截图 256×256",
        category="guess",
        detail=(
            "随机挑一张地图，随机裁一块 256×256 的截图让你猜。\n"
            "会自动跳过纯色/没信息的区域，所以不会给你一块纯黑。\n"
            "群里是整个群共享一道题：谁都能答、谁都能放弃，\n"
            "上一题没结束要先 *guess_giveup 才能出新题。"
        ),
        examples=("*guess_start",),
    ),
    "guess_start_hard": Cmd(
        usage="*guess_start_hard",
        summary="出题，截图 128×128",
        category="guess",
        detail="和 *guess_start 一样，只是截图变成 128×128，面积只有四分之一。",
        examples=("*guess_start_hard",),
    ),
    "guess_start_ultra": Cmd(
        usage="*guess_start_ultra",
        summary="出题，截图 64×64",
        category="guess",
        detail="和 *guess_start 一样，截图 64×64，三档里最小的。",
        examples=("*guess_start_ultra",),
    ),
    "guess": Cmd(
        usage="*guess 答案",
        summary="回答当前猜图题",
        category="guess",
        detail=(
            "回答当前这道题。必须用这个命令，直接在群里发地图名是不算的。\n"
            "比对时会忽略大小写、空格和常见标点。\n"
            "答对：把原图发出来并用红框标出截图是从哪截的。\n"
            "答错：给你的消息回一个叉，偶尔会把题图再发一遍。\n"
            "注意：大部分地图要用简称/别名才判对，写完整的官方全名多半不认。"
        ),
        examples=("*guess 序章", "*guess prologue"),
        constraints="答题没有冷却限制，随时可以答",
    ),
    "guess_giveup": Cmd(
        usage="*guess_giveup",
        summary="放弃并公布答案",
        category="guess",
        detail=(
            "放弃当前这道题，公布答案并用红框标出截图位置。\n"
            "题目是全群共享的，所以不是出题的人也能放弃。\n"
            "放弃不计入统计，当前这题结束了才能出下一题。"
        ),
        examples=("*guess_giveup",),
        constraints="出题后 45 秒内不能放弃",
    ),
    "guess_count": Cmd(
        usage="*guess_count",
        summary="看全服猜测统计",
        category="guess",
        detail=(
            "看全服累计猜了多少次、猜对多少道。\n"
            "是所有群加起来的总数，不分群也不分人，看不到个人战绩。\n"
            "三档难度记在同一组计数里，出题和放弃不计入。"
        ),
        examples=("*guess_count",),
    ),
    # ---------------------------------------------------------------- fun
    "jrrp": Cmd(
        usage="*jrrp",
        summary="今日人品，每天一次",
        category="fun",
        detail=(
            "抽一个 1-100 的今日人品，按分数给一句点评。\n"
            "每人每天一次，当天再发只会把之前的结果再念一遍。\n"
            "每天零点重置。"
        ),
        examples=("*jrrp",),
    ),
    "zhua": Cmd(
        usage="*zhua",
        summary="随机抓一只小卒",
        category="fun",
        detail=(
            "从图库里随机抓一只小卒，带上名字和描述发给你。\n"
            "想看指定的那只用 *show 名字。"
        ),
        examples=("*zhua",),
        constraints="每人 10 分钟冷却，冷却中会告诉你还剩几秒",
    ),
    "show": Cmd(
        usage="*show 名称",
        summary="按名字看指定的小卒",
        category="fun",
        detail=(
            "按名字看某一只小卒，名字就是 *zhua 抓到时显示的那个。\n"
            "名字不区分大小写；写错了会提示你重输。"
        ),
        examples=("*show mc卒",),
    ),
    "random": Cmd(
        usage="*random 选项1 选项2 ...",
        summary="在选项里随机挑一个",
        category="fun",
        detail=(
            "在你给的几个选项里随机挑一个。选项用空格分开，至少给一个。\n"
            "纠结吃什么的时候用。"
        ),
        examples=("*random 吃饭 睡觉 打游戏",),
    ),
    "map": Cmd(
        usage="*map",
        summary="随机来一张地图",
        category="fun",
        detail="随机给一张地图名，不吃参数。",
        examples=("*map",),
    ),
    "jwz": Cmd(
        usage="*jwz 内容 [时长]",
        summary="健忘症通关体长文",
        category="fun",
        detail=(
            "发一段「我能在患有健忘症的情况下通关X吗？」的模板长文。\n"
            "第一个参数是游戏/作品名，必填。\n"
            "第二个参数是文中「推出已经有…了」的时长，不给就随机一个。"
        ),
        examples=("*jwz 蔚蓝", "*jwz 几何冲刺 8年"),
        constraints="参数太长（超过 100 字）会被忽略",
    ),
    "today": Cmd(
        usage="*today 词1 词2 词3",
        summary="今天是著名大神小作文",
        category="fun",
        detail=(
            "发一段「今天是著名(词1)大神(词2)(词3)的日子……」的祝福小作文。\n"
            "必须正好三个参数：词1 是领域或头衔，词2 是人名，词3 是事件或节日。\n"
            "多一个少一个都不行。"
        ),
        examples=("*today 蔚蓝 小卒 生日",),
        constraints="参数太长（超过 100 字）会被忽略",
    ),
    "ultra": Cmd(
        usage="*ultra [事物 幕后黑手]",
        summary="不要再X了抵制体",
        category="fun",
        detail=(
            "发「不要再X了！X是Y研发的新型压片……」那段抵制体长文。\n"
            "不带参数发写死的原版。\n"
            "要套自己的就给两个参数：第一个是被抵制的东西，第二个是幕后黑手。\n"
            "只给一个参数不会有内容，等于提示你参数不够。"
        ),
        examples=("*ultra", "*ultra 原神 米哈游"),
        constraints="参数太长（超过 100 字）会被忽略",
    ),
    "nsdd": Cmd(
        usage="*nsdd",
        summary="你说的对，但是……",
        category="fun",
        detail=(
            "「你说的对，但是……」那套文学，在几段写死的文案里随机发一段。\n不吃参数。"
        ),
        examples=("*nsdd",),
    ),
    "news": Cmd(
        usage="*news",
        summary="更新公告",
        category="fun",
        aliases=("公告", "新闻"),
        detail="看最近的更新公告。不吃参数。",
        examples=("*news", "*公告"),
    ),
    "戳一戳": Cmd(
        usage="戳一戳小小卒（不是命令）",
        summary="戳它它会戳回来",
        category="fun",
        prefix="",
        detail=(
            "群里戳一戳小小卒，它会戳回来，不发文字。\n"
            "这个不是命令，不用打字，用 QQ 的戳一戳功能就行。"
        ),
        constraints="只在群里有效；需要 QQ 客户端支持戳一戳",
    ),
    # ---------------------------------------------------------------- ai
    "ai": Cmd(
        usage="*ai 内容",
        summary="和小小卒聊天",
        category="ai",
        detail=(
            "和小小卒聊天，跑的是本地模型，别期待太高。\n"
            "会记住最近 5 轮对话当上下文，按群/按私聊分开记。"
        ),
        examples=("*ai 你好", "*ai 帮我想个网名"),
        constraints="个别群里禁用",
    ),
    # say / say_i 不往这里写：mlx_audio 在现在这台机器上跑不了，
    # 老的那套实现也已经废掉了，写进 help 只会让人白试。
}
