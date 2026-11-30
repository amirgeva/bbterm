# bbterm
BBS Terminal

## Testing the graphics extensions

`test_server.py` is a standalone test server (standard library only) that drives the
ANSI subset and the `ESC /` graphics extension so you can check rendering and animation by eye:

    python test_server.py [--port 2323] [--scene N]
    python run.py localhost 2323

Scenes: text & colours, sprite gallery / alpha blending, bouncing sprites using
background store/restore (`ESC/A`, `ESC/B`), frame animation with optional trails,
protocol robustness (fragmented and malformed commands), and a 300-sprite stress test.
In animated scenes the bottom row shows the achieved frame rate and client round-trip latency.
