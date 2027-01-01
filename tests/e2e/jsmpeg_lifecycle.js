// Exercise the actual React component and decoder from the pinned Vite build.
// The transport is synthetic. Never connect to a camera or recorder.
async () => {
  const {r: React, aG: ReactDOM} = await import('/assets/index-N9praSxf.js');
  const {J: Player} = await import('/assets/BirdseyeLivePlayer-CDw_uBEW.js');
  const check = (value, message) => { if (!value) throw new Error(message); };
  check(Player.name === 'JSMpegPlayer', 'unexpected player export');
  const sockets = [];
  window.WebSocket = class extends EventTarget {
    constructor(url) {
      super();
      check(url.endsWith('/live/jsmpeg/synthetic'), 'unexpected source');
      sockets.push(this);
    }
    close() { this.closed = true; }
  };
  const listeners = new Set();
  const add = document.addEventListener.bind(document);
  const remove = document.removeEventListener.bind(document);
  document.addEventListener = (name, fn, options) => {
    if (name === 'visibilitychange') listeners.add(fn);
    add(name, fn, options);
  };
  document.removeEventListener = (name, fn, options) => {
    if (name === 'visibilitychange') listeners.delete(fn);
    remove(name, fn, options);
  };
  const mount = async () => {
    const div = document.createElement('div');
    document.body.appendChild(div);
    const root = ReactDOM.createRoot(div);
    root.render(React.createElement(Player, {
      camera: 'synthetic', width: 320, height: 240,
      containerRef: {current: div}, playbackEnabled: true, useWebGL: false
    }));
    for (let i = 0; i < 200; i++) {
      const player = div.querySelector('.jsmpeg')?.playerInstance;
      if (player) return {player, unmount() { root.unmount(); div.remove(); }};
      await new Promise(resolve => setTimeout(resolve, 10));
    }
    throw new Error('player failed to mount');
  };
  const active = await mount();
  check(listeners.size === 1, 'missing active listener');
  const [first] = listeners;
  const control = new active.player.constructor('synthetic', {
    source: class { connect() {} start() {} destroy() { this.closed = true; } },
    canvas: document.createElement('canvas'), audio: false, pauseWhenHidden: false,
    disableGl: true, disableWebAssembly: true
  });
  control.destroy();
  check(control.source.closed && listeners.size === 1, 'opt-out changed listeners');
  const cycles = 6;
  for (let i = 0; i < cycles; ++i) {
    const before = listeners.size;
    const tile = await mount();
    check(listeners.size === before + 1, 'missing tile listener');
    check(tile.player.video.bits.bytes.buffer.byteLength === 4194304, 'unexpected decoder buffer');
    tile.unmount();
    check(listeners.has(first) && !sockets[0].closed, 'active player disturbed');
  }
  const remaining = listeners.size;
  active.unmount();
  check(sockets.length === cycles + 1 && sockets.every(s => s.closed), 'unclosed sources');
  return {cycles, remaining, detached: listeners.size, closed: sockets.length};
}
