// The connector of @slack/socket-mode 3.0.1 (MIT, Slack Technologies), as the Slack plugin of OpenClaw 2026.9.7 installs it.
// An excerpt of dist/src/SlackWebSocket.js for tests/test_patch_openclaw.py.
    /**
     * The `connect` hook captures the underlying socket into `this.defaultSocket` so `cleanup()` can
     * force-destroy it: undici's `WebSocket` hides its socket and detaches it from the pool at upgrade,
     * leaving no other way to close a stalled peer.
     */
    buildDefaultDispatcher() {
        const baseConnect = (0, undici_1.buildConnector)({});
        return new undici_1.Agent({
            connect: (opts, callback) => {
                baseConnect(opts, (err, socket) => {
                    if (!socket) {
                        callback(err ?? new Error('Socket Mode connector returned no socket'), null);
                        return;
                    }
                    this.defaultSocket = socket;
                    callback(null, socket);
                });
            },
        });
    }
