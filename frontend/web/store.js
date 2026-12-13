'use strict';

// One game context and one write-notification bus for every workspace.
// The Mod dictionary stays on S.assets; this store does not keep a second copy.
const AppStore = {
  currentAppId: '',
  games: [],
  revision: 0,
  lastEvent: null,
  stale: new Set(),
  _listeners: new Set(),
  _writes: {
    library: ['library', 'deployment', 'cloud'],
    deploy: ['library', 'deployment', 'cloud'],
    sync: ['library', 'deployment', 'acquire', 'cloud'],
    backup: ['library', 'deployment', 'cloud'],
  },
  subscribe(listener) {
    this._listeners.add(listener);
    return () => this._listeners.delete(listener);
  },
  snapshot() {
    const assets = (typeof S !== 'undefined' && Array.isArray(S.assets)) ? S.assets : [];
    const game = this.gameById(this.currentAppId);
    return {
      currentAppId: this.currentAppId,
      revision: this.revision,
      games: this.games,
      game,
      cover_url: game.cover_url || '',
      assets,
      deployed: assets.filter(asset => asset.deployed).length,
      favorites: assets.filter(asset => asset.favorite).length,
    };
  },
  setGames(list) {
    this.games = (list || []).map(game => ({
      key: String(game.key ?? game.app_id ?? ''),
      name: String(game.name || ''),
      appId: String(game.app_id ?? game.key ?? ''),
      cover_url: String(game.cover_url || ''),
    }));
    this._emit('games');
  },
  gameById(appId) {
    const key = String(appId ?? this.currentAppId ?? '');
    return this.games.find(game => game.key === key || game.appId === key) || {
      key, name: '', appId: key, cover_url: '',
    };
  },
  setCover(appId, url) {
    const key = String(appId ?? '');
    const clean = String(url || '');
    if (!key || !clean) return false;
    let game = this.games.find(item => item.key === key || item.appId === key);
    if (!game) {
      game = {key, name: '', appId: key, cover_url: ''};
      this.games.push(game);
    }
    if (game.cover_url === clean) return false;
    game.cover_url = clean;
    this._emit('cover');
    return true;
  },
  savedAppId() {
    try {
      return localStorage.getItem('smm.currentAppId') || '';
    } catch (error) {
      return '';
    }
  },
  setCurrentAppId(appId) {
    const next = String(appId ?? '');
    if (!next) return false;
    try {
      localStorage.setItem('smm.currentAppId', next);
    } catch (error) {}
    if (next === this.currentAppId) return false;
    this.currentAppId = next;
    for (const space of ['library', 'deployment', 'acquire', 'cloud']) this.stale.add(space);
    this._emit('game');
    return true;
  },
  adopt(appId) {
    return this.setCurrentAppId(appId);
  },
  noteWrite(kind, options = {}) {
    const spaces = this._writes[kind] || this._writes.library;
    const except = options.except || '';
    for (const space of spaces) {
      if (space !== except) this.stale.add(space);
    }
    this._emit('write', {kind, spaces: spaces.filter(space => space !== except)});
  },
  takeStale(space) {
    return this.stale.delete(space);
  },
  _emit(kind, detail) {
    this.revision += 1;
    this.lastEvent = {
      kind,
      detail: detail || null,
      revision: this.revision,
      currentAppId: this.currentAppId,
    };
    for (const listener of this._listeners) {
      try {
        listener(this.lastEvent);
      } catch (error) {
        console.error(error);
      }
    }
  },
};

window.AppStore = AppStore;
