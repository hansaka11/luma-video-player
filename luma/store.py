"""Remembered state: recent videos and where you stopped watching.

Everything lives in the same QSettings store as the other preferences, as small JSON
strings, so there is no extra file to manage.
"""

import json
import os
import time


class Library:
    MAX_RECENT = 12
    MAX_RESUME = 250
    MIN_START = 8000      # ms: the first few seconds are not worth resuming
    FINISHED = 0.95       # past 95 % of the running time counts as watched: the spot is forgotten
    MIN_LENGTH = 300000   # ms: only videos longer than 5 minutes remember where you stopped

    @classmethod
    def _worth_keeping(cls, pos, dur):
        return dur > cls.MIN_LENGTH and cls.MIN_START <= pos <= dur * cls.FINISHED

    def __init__(self, settings):
        self._settings = settings
        self.recent = self._load("recent_json", [])
        self.resume = self._load("resume_json", {})
        self._dirty = False

    def _load(self, key, default):
        try:
            data = json.loads(str(self._settings.value(key, "")) or "null")
        except (ValueError, TypeError):
            data = None
        return data if isinstance(data, type(default)) else default

    # -- recent
    def push_recent(self, path):
        if path in self.recent:
            self.recent.remove(path)
        self.recent.insert(0, path)
        del self.recent[self.MAX_RECENT:]
        self._dirty = True

    def recent_existing(self):
        return [p for p in self.recent if os.path.exists(p)]

    def clear_recent(self):
        self.recent = []
        self._dirty = True

    # -- resume positions
    def get_resume(self, path):
        """(position_ms, duration_ms) to continue from, or None."""
        entry = self.resume.get(path)
        if not isinstance(entry, dict):
            return None
        try:
            pos, dur = int(entry["pos"]), int(entry["dur"])
        except (KeyError, TypeError, ValueError):
            return None
        if not self._worth_keeping(pos, dur):
            return None
        return pos, dur

    def fraction(self, path):
        entry = self.get_resume(path)
        return entry[0] / float(entry[1]) if entry else None

    def set_resume(self, path, pos, dur):
        """Remember `pos`. For short videos, near the start, or past 95 % it forgets instead."""
        if not self._worth_keeping(pos, dur):
            self.clear_resume(path)
            return
        self.resume[path] = {"pos": int(pos), "dur": int(dur), "ts": time.time()}
        if len(self.resume) > self.MAX_RESUME:
            oldest = sorted(self.resume, key=lambda p: self.resume[p].get("ts", 0))
            for p in oldest[: len(self.resume) - self.MAX_RESUME]:
                del self.resume[p]
        self._dirty = True

    def clear_resume(self, path):
        if path in self.resume:
            del self.resume[path]
            self._dirty = True

    def forget_all(self):
        self.recent, self.resume = [], {}
        self._dirty = True

    def continue_watching(self, limit=3):
        """Recent videos that still have somewhere to resume from, newest first."""
        items = []
        for path in self.recent_existing():
            entry = self.get_resume(path)
            if entry:
                items.append({
                    "path": path,
                    "title": os.path.basename(path),
                    "fraction": entry[0] / float(entry[1]),
                    "remaining": entry[1] - entry[0],
                })
            if len(items) >= limit:
                break
        return items

    def flush(self):
        if not self._dirty:
            return
        self._settings.setValue("recent_json", json.dumps(self.recent))
        self._settings.setValue("resume_json", json.dumps(self.resume))
        self._dirty = False
