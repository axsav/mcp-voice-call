// The call page's loudspeaker: plays the Float32 blocks it is sent, in order, at the context's rate, and silence when it has
// none. The message {flush: true} drops every queued block. At most two minutes of audio wait; a block past that is dropped.
// The message {mark: n} queues a mark: once every block sent before it has played, the worklet posts {played: n} back, so
// the page knows when a preview has really been heard rather than only received. A flush drops queued marks too.
const MAX_QUEUED_SECONDS = 120;

class Play extends AudioWorkletProcessor {
  constructor() {
    super();
    this.queue = []; // Float32Array blocks and {mark} entries, in the order they came
    this.head = 0; // read position in queue[0]
    this.queued = 0; // samples in the queue, the read part of queue[0] included
    this.port.onmessage = (e) => this.receive(e.data);
  }

  receive(data) {
    if (data instanceof Float32Array) {
      if (this.queued + data.length > MAX_QUEUED_SECONDS * sampleRate) return;
      this.queue.push(data);
      this.queued += data.length;
    } else if (typeof data?.mark === "number") {
      this.queue.push({ mark: data.mark });
    } else if (data?.flush === true) {
      this.queue = [];
      this.head = 0;
      this.queued = 0;
    }
  }

  /** Posts the marks at the head of the queue: everything before them has played. */
  passMarks() {
    while (this.queue.length > 0 && !(this.queue[0] instanceof Float32Array)) {
      this.port.postMessage({ played: this.queue.shift().mark });
    }
  }

  process(inputs, outputs) {
    const channels = outputs[0] ?? [], out = channels[0];
    if (!out) return true;
    let i = 0;
    this.passMarks();
    while (i < out.length && this.queue.length > 0) {
      const block = this.queue[0], n = Math.min(out.length - i, block.length - this.head);
      out.set(block.subarray(this.head, this.head + n), i);
      i += n;
      this.head += n;
      if (this.head === block.length) {
        this.queue.shift();
        this.queued -= block.length;
        this.head = 0;
        this.passMarks();
      }
    }
    out.fill(0, i);
    for (let c = 1; c < channels.length; c++) channels[c].set(out);
    return true;
  }
}

registerProcessor("play", Play);
