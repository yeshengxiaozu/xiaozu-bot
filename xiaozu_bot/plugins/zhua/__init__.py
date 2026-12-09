import random
from pathlib import Path

from nonebot import on_command
from nonebot.internal.adapter import Bot, Event, Message
from nonebot.params import CommandArg
from nonebot.permission import SUPERUSER
from nonebot.plugin import PluginMetadata

from xiaozu_bot.utils.adapter_compat import get_user_id, send_image
from xiaozu_bot.utils.json_storage import JsonRedis, plugin_storage

from .config import Config

__plugin_meta__ = PluginMetadata(
    name="zhua",
    description="",
    usage="",
    config=Config,
)

r = JsonRedis(plugin_storage(__file__))

# 图库目录。以前写的是相对当前工作目录，换个地方启动就找不到图。
DATA_DIR = Path(__file__).resolve().parent / "data"

descriptions = {
    "mc卒.png": "小卒穿越进了mc，这是她的样子",
    "UwU卒.png": "UwU",
    "xiaozu-boom.gif": "被*game和充能炸弹气晕的小卒按下了致死量的按钮",
    "仙女棒卒.gif": "OwO",
    "偷窥卒.png": "暗中窥视",
    "加载卒.gif": "不是你这动画怎么加载不出来啊？",
    "可怜卒.png": "可怜",
    "叼花卒.gif": "霸道小卒爱上我",
    "吃吃卒.gif": "好饿好饿好饿（串戏）",
    "哭哭卒.gif": "被泪水淹没",
    "圆锥卒.jpg": "小卒头顶怎么尖尖的",
    "圣诞卒.jpg": "和圣诞帽对比突出一个小卒画了个啥（）",
    "圣诞帽卒.png": "圣诞群头像的废案",
    "巧克力卒.png": "情人节可以吃小卒巧克力吗？",
    "幻想时间卒.gif": "现在是幻想时间",
    "彩虹卒.gif": "awzdsfl",
    "抱心卒.png": "可爱捏*3",
    "拧巴卒.png": "*",
    "按钮卒.gif": "/续标识",
    "捏捏卒.PNG": "这捏头我可太喜欢了",
    "撒娇卒.gif": "求求你了求求你了",
    "擦汗卒.gif": "（尴尬而不失礼貌的笑）",
    "无眼卒.png": "面无表情（但只是没有眼睛）",
    "星星眼卒.png": "(✧ʌ✧)",
    "智慧卒.jpg": "这小卒看上去怎么这么智慧",
    "比心卒.gif": "比心心",
    "泪眼卒.png": "/e 55",
    "火山卒.png": "我有点编不下去了（）",
    "烧杯卒.png": "这也是卒，对吗",
    "爆发卒.png": "卒要爆了",
    "生气卒.gif": "啥比",
    "看烟花卒.png": "小卒把桌面背景都爆出来了（）",
    "简约线条卒.png": "按按钮",
    "极致色彩卒.png": "无语地按按钮",
    "粉卒.png": "粉粉的",
    "红包卒.gif": "要是看到这条能给我发个专属红包就更好了（",
    "红药卒.png": "for the worthy",
    "色块卒.png": "经典出装",
    "草地卒.png": "最普通的小卒，没什么好说的。",
    "野生大卒.jpg": "铸币大卒",
    "闪红卒.gif": "红温了",
    "问号卒.gif": "？？？",
    "面无表情卒.png": "无面人，但是小卒",
    "飞吻卒.gif": "mua",
    "wow卒.png": "owo",
    "卒币大头.png": "铸",
    "神金比心卒.png": "一看就是在某个主播那边进修过",
    "卒瞪.png": "我会一直……一直……看着你……",
    "火柴卒.png": "可以脑子旋转的火柴人",
    "棒棒糖卒.png": "好吃",
    "chud卒.jpg": "蔚蓝已经沦陷，亿万人必须奥欻",
    "路障卒.jpg": "有点防护能力，但是不防boom",
    "野生克星.jpg": "最基本的刺型。没什么好说的。",
    "思考卒.jpg": "别吵，卒在烧烤",
    "game卒.jpg": "*开枪自己",
    "X卒.png": "> <",
    "按钮卒.png": "xiaozu-notboom",
    "流泪卒.png": "[委屈]",
    "黑脸卒.png": "生气了",
    "GD像素卒.png": "小卒来到GD世界直接硬刚这里的Plat Demon, 这是她发生的变化",
    "刺头卒.jpg": "事实证明刺头人身还是太反人类了",
    "禁止卡卒.png": "禁止卡卒卡我启动了",
    "钓鱼卒.jpg": "喜欢我总次数56空军5次吗",
    "强制play卒.jpg": "糟糕，一群黑衣人把你强制拉进了一个黑色酒馆，似乎你不满足他们的目标是出不来了！",
    "水印卒.png": "我要声明一下 真正的水印人打个盗图sm都要打成浮雕的",
    "电击卒.jpg": "电所有人前列腺",
}

zhua = on_command("zhua")
show = on_command("show")
zhua_test = on_command("zhua_test", permission=SUPERUSER)


_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})


def _available_files() -> list[str]:
    """只在磁盘上真的存在的图片里抽。

    descriptions 是手写的，曾经有一个键（"禁止卡卒.jpg"）指向的文件实际叫
    .png，于是 *zhua 有 1/65 的概率抽中它、然后 send_image 抛
    FileNotFoundError，用户什么都收不到。反过来磁盘上有而字典里没有的文件
    也该能抓到（描述留空即可），所以候选项以目录为准、字典只作注解。
    """
    if not DATA_DIR.is_dir():
        return []
    return sorted(
        path.name
        for path in DATA_DIR.iterdir()
        if path.is_file() and path.suffix.lower() in _IMAGE_SUFFIXES
    )


@zhua.handle()
async def handle_zhua(bot: Bot, event: Event) -> None:
    user_id = get_user_id(event)
    cooldown_key = f"zhua_cd_{user_id}"
    if r.get(cooldown_key) == "waiting":
        remaining = r.ttl(cooldown_key)
        if remaining != -2:
            await zhua.finish(f"别抓啦，{remaining}秒后再来吧", at_sender=True)

    candidates = _available_files()
    if not candidates:
        await zhua.finish("小卒们都跑光了（目录里没有图片）")

    file_name = random.choice(candidates)
    name = file_name.rsplit(".", 1)[0]
    image_path = DATA_DIR / file_name
    # 冷却必须在发图**之前**写：放在后面时，连发两条都会在开头读到
    # "没有冷却"，于是 10 分钟冷却被直接绕过。
    r.set(cooldown_key, "waiting", ex=600)
    try:
        await send_image(
            bot,
            event,
            image_path,
            before="恭喜你抓到一个小卒！\n",
            after=f"\n{name}\n{descriptions.get(file_name, '')}",
            at_sender=True,
        )
    except Exception:
        # 没发出去就别把冷却占着
        r.delete(cooldown_key)
        raise
    await zhua.finish()


@show.handle()
async def handle_show(bot: Bot, event: Event, arg: Message = CommandArg()) -> None:
    folder_path = DATA_DIR
    args = str(arg).split()
    if not args:
        await show.finish("请输入一个名称！")

    # descriptions 的键是带扩展名的文件名（"mc卒.png"），但用户输入的是不带扩展名的名字。
    # 原来校验用的是去扩展名的名字、发图那圈却拿带扩展名的键去比，永远相等不了，
    # 输对名字反而一声不吭。另外原来还把输入 lower() 了，UwU卒 这种带大写的永远匹配不上。
    #
    # 候选来自磁盘而不是 descriptions：*zhua 抽的是目录里的图片，没写描述的图也
    # 会显示名字，只查字典就会出现「照着刚显示的名字点播，返回名字错误」。
    query = args[0].strip().lower()
    for file_name in _available_files():
        stem = file_name.rsplit(".", 1)[0]
        if stem.lower() == query:
            description = descriptions.get(file_name, "")
            after = f"\n{stem}\n{description}" if description else f"\n{stem}"
            await send_image(
                bot,
                event,
                folder_path / file_name,
                after=after,
                at_sender=True,
            )
            await show.finish()

    await show.finish("请输入一个正确的名称！")


@zhua_test.handle()
async def handle_zhua_test() -> None:
    file_names = _available_files()
    await zhua_test.send(str([f'["{i}"] = ""' for i in file_names]))
    await zhua_test.finish()
