import time
from copy import deepcopy

from xiaozu_bot.utils.plugin_state import PluginState, timed_record


class GuessState(PluginState):
    name = "guess"
    sections = ("sessions", "cooldowns", "statistics")
    expiring = "cooldowns"

    def validate(self, data):
        super().validate(data)
        for session in data["sessions"].values():
            if not isinstance(session, dict) or not all(isinstance(v, str) for v in session.values()):
                raise ValueError("Invalid guess session")
        if any(type(n) is not int for n in data["statistics"].values()):
            raise ValueError("Invalid guess statistics")

    def session(self, key):
        with self.lock:
            return self.data["sessions"].get(key, {}).copy()

    def snapshot(self, key):
        with self.lock:
            return self.session(key), deepcopy(self.data["cooldowns"].get(key))

    def restore(self, key, previous):
        session, cooldown = previous
        with self.change() as data:
            for section, record in (("sessions", session), ("cooldowns", cooldown)):
                if record:
                    data[section][key] = record.copy()
                else:
                    data[section].pop(key, None)

    def start(self, key, answer, position, image_path):
        session = {"answer": answer, "position": position, "image_path": image_path}
        self.restore(key, (session, timed_record(answer, time.time() + 45)))

    def remove_cooldown(self, key):
        with self.change() as data:
            data["cooldowns"].pop(key, None)

    def clear(self, key):
        with self.change() as data:
            data["sessions"].pop(key, None)

    def increment(self, counter):
        with self.change() as data:
            counters = data["statistics"]
            counters[counter] = counters.get(counter, 0) + 1

    def count(self, counter):
        with self.lock:
            return self.data["statistics"].get(counter)
