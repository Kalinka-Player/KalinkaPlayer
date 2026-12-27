// Injected only into the test tab. All timestamps use this page's performance clock.
(() => {
  const queue = new WebSocket('ws://' + location.host + '/queue/ws');
  const marks = [];
  let run, previous, current;
  const probe = URL.createObjectURL(new Blob([`
    class Probe extends AudioWorkletProcessor {
      last = 0;
      process(inputs) {
        const samples = inputs[0][0];
        for (let i = 0; i < (samples?.length ?? 128); ++i) {
          const level = Math.round((samples?.[i] ?? 0) * 8);
          if (level !== this.last) {
            this.last = level;
            this.port.postMessage({level, at: (currentFrame + i) / sampleRate});
          }
        }
        return true;
      }
    }
    registerProcessor('probe', Probe);`], {type: 'text/javascript'}));
  const contexts = new WeakMap();
  function record(node) {
    const ctx = node.context;
    if (!contexts.has(ctx)) {
      const ready = ctx.audioWorklet.addModule(probe).then(() => {
        const sink = new AudioWorkletNode(ctx, 'probe');
        sink.connect(ctx.destination);
        sink.port.onmessage = ({data: {level, at}}) => {
          const when = (ctx === previous && run)
            ? run.clock + at * 1000
            : performance.now() + (at - ctx.currentTime) * 1000;
          if (run) run.transitions.push([level, +(when - run.sent).toFixed(2)]);
          if (level === 0) {
            if (run?.presented) run.underruns++;
            else if (run && previous === ctx) run.cut ??= when;
            return;
          }
          previous = ctx;
          current = level;
          if (run?.cut !== undefined && level !== run.level) run.wrong = true;
          if (run && !run.presented && level === run.level) {
            run.presented = when;
            run.observed = performance.now();
          }
        };
        return sink;
      });
      contexts.set(ctx, ready);
    }
    contexts.get(ctx).then(sink => node.connect(sink));
  }
  const start = AudioBufferSourceNode.prototype.start;
  AudioBufferSourceNode.prototype.start = function(when, ...args) {
    if (run?.open && !run.schedule) run.schedule = performance.now();
    record(this);
    start.call(this, when, ...args);
  };
  const post = Worker.prototype.postMessage;
  const readers = new WeakSet();
  Worker.prototype.postMessage = function(data, ...args) {
    if (data.type === 'open') {
      if (run) {
        run.open = performance.now();
        delete run.decoded;
        delete run.sample;
        delete run.schedule;
        run.worker = this;
        run.epoch = new URL(data.uri).searchParams.get('epoch');
      }
      if (!readers.has(this)) {
        readers.add(this);
        this.addEventListener('message', ({data}) => {
          if (!run || this !== run.worker || run.decoded || !data.planes) return;
          if (data.epoch && data.epoch !== run.epoch) return;
          run.decoded = performance.now();
          run.sample = Math.round(data.planes[0][0] * 8);
        }, {capture: true});
      }
    }
    post.call(this, data, ...args);
  };
  queue.addEventListener('message', ({data}) => {
    const event = JSON.parse(data);
    if (!run || event.event_type !== 'state_changed') return;
    const state = event.state;
    if (state.position === 0) run.zero = true;
    if (state.position < run.target || state.position >= run.target + 1000) return;
    run.visible ??= performance.now();
    if (state.state === 'PLAYING') run.playing ??= performance.now();
  });
  window.seekProbe = async targets => {
    const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
    for (let i = 0; i < 200 && current !== 1; ++i) await wait(10);
    if (current !== 1) throw new Error('Initial marker missing');
    for (const commands of targets) {
      const target = commands.at(-1);
      run = {target, underruns: 0, level: {37000: 3, 12000: 2, 65000: 4}[target]};
      run.transitions = [];
      const sent = run.sent = performance.now();
      run.clock = sent - previous.currentTime * 1000;
      for (const position_ms of commands)
        queue.send(JSON.stringify({command: 'seek', position_ms}));
      while (!run.presented || !run.playing) {
        if (performance.now() - sent > 3000)
          throw new Error('Target missing for ' + target);
        await wait(5);
      }
      await wait(marks.length >= targets.length - 4 ? 500 : 35);
      const values = {};
      for (const key of ['open', 'decoded', 'schedule', 'visible', 'playing', 'cut', 'presented', 'observed'])
        if (run[key] !== undefined) values[key] = +(run[key] - sent).toFixed(2);
      marks.push({
        target, sample: run.sample, zero: !!run.zero, wrong: !!run.wrong,
        transitions: run.transitions, underruns: run.underruns, ...values,
      });
      run = null;
    }
    return marks;
  };
})();
