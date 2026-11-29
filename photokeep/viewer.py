"""The copy as the viewer shows it: the folded log, where each file goes, the index, and the write path that
turns a click (trash, favorite, hide, album) into events and file moves."""
import threading
from pathlib import Path

from photokeep import events
from photokeep.cache import Cache
from photokeep.fsops import apply_layout, inside, plan_layout, scan
from photokeep.library import Library, locked
from photokeep.paths import assign
from photokeep.state import State, fold

WHOLE_ALBUM = ("album.rename", "album.delete")  # act on every item of an album, hidden or trashed ones too
IN_PLACE = ("favorite", "hide", "unhide", "album.add", "album.remove", *WHOLE_ALBUM)  # actions that move no file
TRASH_REASON = "Deleted in Photos"


class Viewer:
    """The copy as the viewer shows it: the folded log, where it puts each file, and the index."""

    def __init__(self, lib: Library):
        self.lib = lib
        self.cache = Cache(lib)
        self.lock = threading.Lock()  # request threads share the state, the paths and the index
        self.sizes: dict[str, int] | None = None
        self.state = State()
        self.paths: dict[str, dict[str, str]] = {}
        with self.lock:
            self.catch_up()

    def _log_sizes(self) -> dict[str, int]:
        return {p.name: p.stat().st_size for p in self.lib.log_dir.glob("*.jsonl")}

    def _fold(self) -> dict[str, int]:
        """Re-fold the logs; return their sizes, taken first so a line appended meanwhile is never missed.

        The caller records the sizes once the index has caught up too, so a failure is retried next request.
        """
        sizes = self._log_sizes()
        self.state = fold(events.read_all(self.lib))
        self.paths = assign(self.state)
        return sizes

    def catch_up(self) -> None:
        """Re-fold and re-index if another process (sync, import) has written to the logs; caller holds lock."""
        if self._log_sizes() != self.sizes:
            sizes = self._fold()
            self.cache.refresh(render=False)
            self.sizes = sizes

    def items(self, hidden: bool) -> list[dict]:
        with self.lock:
            self.catch_up()
            return [i for i in self.cache.items_json() if hidden or not i["hi"]]

    def is_hidden(self, item_id: str) -> bool:
        with self.lock:
            self.catch_up()
            item = self.state.items.get(item_id)
            return bool(item and item.hidden)

    def pin(self) -> dict | None:
        with self.lock:
            self.catch_up()
            return self.state.pin

    def set_pin(self, record: dict) -> None:
        with self.lock, locked(self.lib):
            events.append(self.lib, [events.new_event(self.lib, "pin", **record)])
            self.sizes = self._fold()  # a pin changes no index row

    def roles(self, item_id: str) -> dict[str, str] | None:
        """The item's paths by role (main, live), or None when the log shows no such item."""
        with self.lock:
            self.catch_up()
            return self.paths.get(item_id)

    def file(self, rel: str | None) -> Path | None:
        # Paths come from logs that other drives wrote too: only files inside originals/ and trash/ are served.
        path = self.lib.root / rel if rel else None
        return path if path and inside(self.lib, path) else None

    def _changes(self, action: str, ids: list[str], value: bool, album: str | None, to: str | None) -> list[dict]:
        if action == "album.rename":  # one event renames the album on every item
            return [events.new_event(self.lib, "album.rename", kind="album", album=album, to=to)] if ids and to != album else []
        if action == "album.delete":  # the album goes; its photos stay
            return [events.new_event(self.lib, "album.remove", item=i, kind="album", album=album) for i in ids]
        return [e for i in dict.fromkeys(ids) if (e := self._change(action, i, value, album))]

    def _change(self, action: str, item_id: str, value: bool, album: str | None) -> dict | None:
        """The event that makes this change to the item, or None when there is nothing to change."""
        item = self.state.items[item_id] if item_id in self.paths else None
        match action:
            case "album.add" if item and ("album", album) not in item.albums:
                return events.new_event(self.lib, "album.add", item=item_id, kind="album", album=album)
            case "album.remove" if item and ("album", album) in item.albums:
                return events.new_event(self.lib, "album.remove", item=item_id, kind="album", album=album)
            case "trash" if item and item.status == "live":
                return events.new_event(self.lib, "trash", item=item_id, reason=TRASH_REASON)
            case "restore" if item and item.status == "trashed":
                return events.new_event(self.lib, "restore", item=item_id)
            case "delete" if item and item.status == "trashed":
                return events.new_event(self.lib, "purge", item=item_id)
            case "hide" if item and not item.hidden:
                return events.new_event(self.lib, "hide", item=item_id)
            case "unhide" if item and item.hidden:
                return events.new_event(self.lib, "unhide", item=item_id)
            case "favorite" if item and item.favorite != value:
                return events.new_event(self.lib, "favorite" if value else "unfavorite", item=item_id)
        return None

    def write(self, action: str, ids: list[str], value: bool = False, album: str | None = None,
              to: str | None = None) -> dict:
        """Log the change for each item it changes, move files to match, and return the rows it touched."""
        with self.lock, locked(self.lib):
            self.catch_up()  # under the copy lock, so no other writer appends between this read and ours
            if action in WHOLE_ALBUM:
                ids = sorted(i for i, it in self.state.items.items() if ("album", album) in it.albums)
            changes = self._changes(action, ids, value, album, to)
            touched = set(ids)
            if changes:
                before = self.paths
                events.append(self.lib, changes)
                sizes = self._fold()
                # Deleting forever frees a name, so another item can move to it.
                touched |= {i for i in before.keys() | self.paths.keys() if before.get(i) != self.paths.get(i)}
                # The index follows the log, so it is updated before the files: a failed move leaves it right.
                self.cache.refresh_items(touched)
                self.sizes = sizes
            # Favorites move nothing, and scanning every file is most of a write's time. Every other action
            # lays the files out even when it logs nothing new: a retry then finishes a move that failed.
            if action not in IN_PLACE:
                failed = apply_layout(self.lib, plan_layout(self.lib, self.state, scan(self.lib)))
                if failed:  # shown in the page; the next request retries the move
                    path, reason = failed[0]
                    raise OSError(f"{len(failed)} files could not be moved, first {path}: {reason}")
            rows = self.cache.items_json(touched)
        return {"items": rows, "gone": sorted(touched - {r["id"] for r in rows})}
