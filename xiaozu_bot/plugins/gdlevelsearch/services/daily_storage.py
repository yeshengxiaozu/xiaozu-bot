import time

from xiaozu_bot.utils.plugin_state import PluginState, timed_record


class DailyState(PluginState):
    name = "dailydemon"
    sections = ("daily_levels",)
    expiring = "daily_levels"

    def empty(self):
        return {**super().empty(), "recent_level_ids": []}

    def validate(self, data):
        super().validate(data)
        if not isinstance(data["recent_level_ids"], list):
            raise TypeError("Invalid recent levels")

    def recent(self):
        with self.lock:
            return list(self.data["recent_level_ids"])

    def save_day(self, day, level_id, recent, seconds):
        with self.change() as data:
            data["daily_levels"][day] = timed_record(str(level_id), time.time() + seconds)
            data["recent_level_ids"] = recent

    def remember(self, ids):
        with self.change() as data:
            data["recent_level_ids"] = list(ids)
