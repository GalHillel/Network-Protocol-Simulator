// The events of one run, and everything that can be derived from them.
// Nothing here invents data: each object points back to the event it came from.

const median = (list) => [...list].sort((a, b) => a - b)[list.length >> 1] ?? 0;

export class Recording {
  constructor(brief) {
    this.brief = brief;
    this.events = [];
    this.packets = []; // what reached the link, in order
    this.marks = []; // what the two ends noticed
    this.troubles = []; // times of losses and timeouts, for the time line
    this.byId = new Map();
    this.size = 0;
    this.last = 0;
    this.firstSeq = 0;
  }

  get id() { return this.brief.id; }
  get plan() { return this.brief.plan; }
  get running() { return this.brief.status === "running"; }
  get delay() { return this.plan.profile.latency_ms / 1000; }
  get chunk() { return this.plan.protocol === "http" ? 1200 : this.plan.chunk; }
  get pieces() { return Math.ceil(this.size / this.chunk); }

  /** The time of the last event that matters, so the replay does not end in silence. */
  get end() { return this.last; }

  add(event) {
    this.events.push(event);
    const { t, source, kind, data } = event;
    if (source === "lab") return;
    this.last = Math.max(this.last, t);
    if (source === "link") this.#link(event);
    else if (kind === "open") this.size = data.size;
    else if (kind === "receive") this.size = data.of;
    else if (kind === "timeout") {
      const from = data.waited_ms ? t - data.waited_ms / 1000 : t;
      const text = data.waited_ms ? `No receipt for ${Math.round(data.waited_ms)} ms` : "No answer";
      this.marks.push({ side: source, t, from, text, kind });
      this.troubles.push({ t, kind });
    } else if (kind === "duplicate") this.marks.push({ side: source, t, text: `Already has ${data.index}`, kind });
    else if (kind === "held") this.marks.push({ side: source, t, text: `Keeps ${data.index}`, kind });
    else if (kind === "verified") this.marks.push({ side: source, t, text: "Hash is correct", kind });
    else if (kind === "failed") this.marks.push({ side: source, t, text: "Gave up", kind });
    else if (kind === "send_data" && data.cause === "fast") this.marks.push({ side: source, t, text: `${data.index} is missing`, kind });
  }

  #link({ id, t, kind, data, packet }) {
    if (kind === "deliver" || kind === "local_drop") {
      const item = this.byId.get(data.packet);
      if (item && kind === "deliver") item.outs.push(t);
      return;
    }
    const item = {
      event: id, inspect: packet, t, ...data, outs: [], lost: kind === "drop",
      // A lost packet has no arrival. It is drawn to a point inside the link.
      stop: 0.42 + ((data.packet * 37) % 17) / 100,
    };
    this.packets.push(item);
    this.byId.set(data.packet, item);
    if (item.lost) this.troubles.push({ t, kind: "loss" });
  }

  /** When copy `n` arrives: measured if it has arrived, else what the link planned. */
  arrival(packet, n = 0) {
    return packet.outs[n] ?? packet.t + (packet.delay_ms ?? this.delay * 1000) / 1000;
  }

  roundTrip() {
    const delays = this.packets.slice(0, 200).filter((p) => !p.lost).map((p) => p.delay_ms ?? 0);
    return Math.max((2 * median(delays)) / 1000, 0.002);
  }
}

export const PIECE = { none: 0, sent: 1, lost: 2, held: 3, done: 4 };

/** The state of both ends at one moment, kept by applying events in order. */
export class Progress {
  constructor(recording) {
    this.recording = recording;
    this.reset();
  }

  reset() {
    this.next = 0;
    this.pieces = new Map();
    this.flight = new Map();
    this.held = 0;
    this.expected = 0;
    this.received = 0;
    this.content = [];
    this.rtt = [];
    this.delivered = [[0, 0]];
    this.count = { sent: 0, again: 0, timeouts: 0, lost: 0, duplicates: 0, wire: 0 };
    this.sender = "Not started";
    this.receiver = "Not started";
    this.hash = "";
    this.version = (this.version ?? 0) + 1;
  }

  /** Apply everything up to `time`. Going back starts again from the beginning. */
  seek(time) {
    const { events } = this.recording;
    if (this.next && events[this.next - 1].t > time) this.reset();
    let changed = false;
    while (this.next < events.length && events[this.next].t <= time) {
      this.#apply(events[this.next]);
      this.next += 1;
      changed = true;
    }
    return changed;
  }

  get armed() {
    // The timer that will expire first.
    let first = null;
    for (const item of this.flight.values()) {
      if (!first || item.t + item.rto < first.t + first.rto) first = item;
    }
    return first;
  }

  #apply({ t, source, kind, data, bytes }) {
    const { count, pieces, flight } = this;
    if (source === "link") {
      if (kind === "packet" || kind === "drop") count.wire += data.size;
      if (kind === "drop") {
        count.lost += 1;
        if (data.type === "DATA" && pieces.get(data.index) !== PIECE.done) pieces.set(data.index, PIECE.lost);
      }
      // A timer stops when the receipt arrives, not when it is sent.
      const arrived = kind === "deliver" ? this.recording.byId.get(data.packet) : null;
      if (arrived?.type === "ACK") {
        for (const index of flight.keys()) if (index < arrived.index) flight.delete(index);
      }
      return;
    }
    switch (kind) {
      case "send_open": this.receiver = `Asking for the file${data.attempt > 1 ? `, attempt ${data.attempt}` : ""}`; break;
      case "connected": this.receiver = "Connected, asking for the file"; break;
      case "open": this.sender = "Offering the file"; break;
      case "request": this.sender = "Reading the request"; break;
      case "response": this.sender = `Answered with status ${data.status}. TCP resends on its own, out of our sight.`; break;
      case "send_data": {
        count.sent += 1;
        if (data.cause !== "new") count.again += 1;
        if ((pieces.get(data.index) ?? 0) < PIECE.held) pieces.set(data.index, PIECE.sent);
        flight.set(data.index, { t, rto: data.rto_ms / 1000, index: data.index });
        const again = data.cause !== "new" ? `Sending piece ${data.index} again, attempt ${data.attempt}` : "";
        this.sender = again || (data.in_flight > 1 ? `${data.in_flight} pieces on their way` : `Waiting for the receipt of piece ${data.index}`);
        break;
      }
      case "send_fin": flight.clear(); this.sender = "All sent. Waiting for the hash check."; break;
      case "timeout":
        count.timeouts += 1;
        break;
      case "rtt": this.rtt.push([t, data.sample_ms, data.rto_ms]); flight.delete(data.index); break;
      case "send_ack":
        this.expected = data.index; this.held = data.held;
        this.receiver = data.held ? `Needs piece ${data.index}. Keeps ${data.held} that came early.` : `Needs piece ${data.index}`;
        break;
      case "deliver": case "receive":
        this.received = data.total;
        this.delivered.push([t, data.total]);
        if (kind === "deliver") pieces.set(data.index, PIECE.done);
        else this.receiver = "Reading the stream";
        if (bytes) this.content.push(bytes);
        break;
      case "held": pieces.set(data.index, PIECE.held); break;
      case "duplicate": count.duplicates += 1; break;
      case "verified": this.hash = data.sha256; this.receiver = "Has the whole file. The hash is correct."; break;
      case "complete": if (data.sha256) { this.hash = data.sha256; this.receiver = "Has the whole file. The hash is correct."; } break;
      case "closed": flight.clear(); this.sender = data.state === "done" ? "Finished" : `Gave up after ${count.timeouts} timeouts`; break;
      case "failed": {
        const text = data.message ? `Stopped: ${data.message}.` : "Stopped";
        if (source === "client") this.receiver = text; else { this.sender = text; flight.clear(); }
        break;
      }
      default:
    }
  }
}
