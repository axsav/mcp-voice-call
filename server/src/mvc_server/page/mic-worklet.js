// The call page's microphone: posts the first channel of every input block to the main thread, which cuts it into frames.
// An input with no channel (a track the system muted, or one that ended) posts silence of the block's length instead: the
// frames must never stop, since the server takes five seconds without one, in a call, for a page that is gone.
// The output stays silent; the node is connected to the destination only so that every browser keeps running it.
class Mic extends AudioWorkletProcessor {
  process(inputs, outputs) {
    const channel = inputs[0]?.[0];
    // A copy: the engine reuses its buffers. Its memory then moves to the main thread instead of being copied again.
    const block = channel ? new Float32Array(channel) : new Float32Array(outputs[0]?.[0]?.length ?? 128);
    this.port.postMessage(block, [block.buffer]);
    for (const out of outputs[0] ?? []) out.fill(0);
    return true;
  }
}

registerProcessor("mic", Mic);
