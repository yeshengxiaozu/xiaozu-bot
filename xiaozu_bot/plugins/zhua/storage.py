from xiaozu_bot.utils.plugin_state import PluginState


class CatchState(PluginState):
    name = "zhua"
    sections = ("cooldowns",)
    expiring = "cooldowns"

    def start(self, user):
        self.put(user, "waiting", 600)

    def cancel(self, user):
        with self.change() as data:
            data["cooldowns"].pop(str(user), None)
