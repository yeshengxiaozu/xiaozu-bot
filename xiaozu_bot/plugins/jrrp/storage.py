from xiaozu_bot.utils.plugin_state import PluginState


class LuckState(PluginState):
    name = "jrrp"
    sections = ("users",)
    expiring = "users"

    def save_luck(self, user, value, seconds):
        self.put(user, str(value), seconds)
