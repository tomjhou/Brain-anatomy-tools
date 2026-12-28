"""Runs Cellpose for the XLEF viewer, as a process of its own in Cellpose's own Python environment (see cellpose_engine.py): Cellpose
and PyTorch take some 6 GB and are never installed into the environment these programs share.

It answers requests on standard input, one at a time, on standard output. Both ways a message is 4 bytes (its length, little-endian),
that much JSON, and then as many raw bytes as the JSON's "bytes" says (a request's pixels). Anything printed goes to standard error.

Usage:  python cellpose_worker.py            answer requests
        python cellpose_worker.py download   fetch the model, then exit"""
import json
import os
import struct
import sys

OUT = os.fdopen(os.dup(1), "wb")
os.dup2(2, 1)                       # (whatever a library prints must not land among the answers)
sys.stdout = sys.stderr


def send(**message):
    data = json.dumps(message, separators=(",", ":")).encode()
    OUT.write(struct.pack("<I", len(data)) + data)
    OUT.flush()


def receive():
    head = sys.stdin.buffer.read(4)
    if len(head) < 4:
        return None, b""
    message = json.loads(sys.stdin.buffer.read(struct.unpack("<I", head)[0]))
    return message, sys.stdin.buffer.read(message.get("bytes", 0))


def main():
    import cv2
    import numpy as np
    import torch
    from cellpose import models
    import cell_outlines
    gpu = torch.cuda.is_available() or (getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available())
    model = models.CellposeModel(gpu=gpu)
    if "download" in sys.argv[1:]:
        return
    send(ready=True, device=torch.cuda.get_device_name(0) if torch.cuda.is_available() else str(model.device), gpu=bool(gpu))
    batch = 4

    def label(im, cellprob):
        nonlocal batch
        while True:
            try:
                return model.eval(im[..., None].astype(np.float32), channel_axis=-1, batch_size=batch, cellprob_threshold=cellprob)[0]
            except torch.cuda.OutOfMemoryError:
                torch.cuda.empty_cache()
                if batch == 1:
                    raise RuntimeError("the graphics card's memory is full: close other programs that use it, and try again") from None
                batch = 1

    while True:
        q, data = receive()
        if q is None:
            return
        try:
            stack = np.frombuffer(data, q["dtype"]).reshape(q["shape"])
            f = q["scale"]
            small = [im if f == 1 else cv2.resize(im, (im.shape[1] // f, im.shape[0] // f), interpolation=cv2.INTER_AREA) for im in stack]
            masks = []
            for k, im in enumerate(small):
                flat = im.max() == im.min()             # (nothing there: beyond the scan's edge)
                masks.append(np.zeros(im.shape, np.int32) if flat else np.asarray(label(im, q["cellprob"])).astype(np.int32))
                send(progress=k + 1)
            send(cells=cell_outlines.cells_from(masks, small, f, q["px_um"], q["min_um"], q["max_um"]))
        except Exception as e:
            import traceback
            traceback.print_exc()
            send(error=str(e) or type(e).__name__)


if __name__ == "__main__":
    main()
