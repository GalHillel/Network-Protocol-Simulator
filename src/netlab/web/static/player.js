// Moves one clock over a recording. Everything on the page shows the same moment.

export class Player extends EventTarget {
  constructor() {
    super();
    this.recording = null;
    this.time = 0;
    this.speed = 0.2;
    this.playing = false;
    this.ended = false;
    let before = performance.now();
    const frame = (now) => {
      this.#advance(Math.min(now - before, 100) / 1000);
      before = now;
      requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
  }

  open(recording, { time = 0, play = true } = {}) {
    this.recording = recording;
    this.time = time;
    this.ended = false;
    this.playing = play;
    this.#tell("open");
    this.#tell("state");
  }

  get end() { return this.recording?.end ?? 0; }

  toggle(play = !this.playing) {
    if (!this.recording) return;
    if (play && this.ended) { this.time = 0; this.ended = false; }
    this.playing = play;
    this.#tell("state");
  }

  seek(time) {
    if (!this.recording) return;
    this.time = Math.max(0, Math.min(time, this.end));
    this.ended = !this.recording.running && this.time >= this.end;
    if (this.ended) this.playing = false;
    this.#tell("state");
  }

  /** Go to the packet before or after this moment. */
  step(direction) {
    const times = this.recording?.packets.map((packet) => packet.t) ?? [];
    const target = direction > 0
      ? times.find((t) => t > this.time + 1e-6)
      : times.filter((t) => t < this.time - 1e-6).at(-1);
    this.playing = false;
    this.seek(target ?? (direction > 0 ? this.end : 0));
  }

  #advance(seconds) {
    if (!this.recording || !this.playing) return;
    this.time += seconds * this.speed;
    if (this.time >= this.end) {
      this.time = this.end;
      if (!this.recording.running) {
        this.playing = false;
        this.ended = true;
        this.#tell("state");
        this.#tell("ended");
      }
    }
  }

  #tell(name) { this.dispatchEvent(new Event(name)); }
}
