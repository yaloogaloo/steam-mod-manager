"""Watch only active edit workspaces. Publishing always rechecks the bytes."""

from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, QObject, QRunnable, QTimer, Signal


class _Observe(QRunnable):
    def __init__(self, watch, identity):
        super().__init__()
        self.watch = watch
        self.identity = identity

    def run(self):
        try:
            with self.watch.bridge.resources.bind():
                paths = self.watch.provider.observe_workspace(self.identity)
        except (ValueError, OSError, RuntimeError):
            paths = None
        self.watch.observed.emit(self.identity, paths)


class CloudWorkspaceWatch(QObject):
    observed = Signal(str, object)

    def __init__(self, bridge):
        super().__init__(bridge)
        self.bridge = bridge
        self.provider = bridge.cloud.current_assets
        self.watcher = QFileSystemWatcher(self)
        self.by_identity = {}
        self.active = set()
        self.changed = set()
        self.watcher.directoryChanged.connect(self._changed)
        self.watcher.fileChanged.connect(self._changed)
        self.observed.connect(self._finish)
        self.timer = QTimer(self)
        self.timer.setInterval(700)
        self.timer.timeout.connect(self._flush)
        self.timer.start()
        self.periodic = QTimer(self)
        self.periodic.setInterval(15000)
        self.periodic.timeout.connect(self._reconcile_open)
        self.periodic.start()
        workspaces = self.provider.root / 'workspaces'
        if workspaces.is_dir():
            from core.cloud_game_identity import canonical_uuid
            self.changed.update(path.name for path in workspaces.iterdir()
                                if canonical_uuid(path.name) == path.name)

    def arm(self, identity):
        self.changed.add(identity)

    def _changed(self, path):
        changed = Path(path)
        for identity in self.by_identity:
            if changed.is_relative_to(self.provider.root / 'workspaces' / identity):
                self.arm(identity)
                break

    def _reconcile_open(self):
        self.changed.update(self.by_identity)

    def _flush(self):
        for identity in self.changed - self.active:
            self.active.add(identity)
            self.changed.discard(identity)
            self.bridge.pool.start(_Observe(self, identity))

    def _finish(self, identity, paths):
        self.active.discard(identity)
        if paths is None:
            return
        previous = self.by_identity.pop(identity, set())
        if previous:
            previous.intersection_update(self.watcher.files() + self.watcher.directories())
            if previous:
                self.watcher.removePaths(sorted(previous))
        if paths:
            subscribed = sorted(paths, key=lambda raw: (len(Path(raw).parts), raw))[:4096]
            self.watcher.addPaths(subscribed)
            self.by_identity[identity] = set(subscribed)

    def stop(self):
        self.timer.stop()
        self.periodic.stop()
        self.changed.clear()
