# Integration tests

End-to-end tests of the CLI against a real Stalwart server in a local container.
They are skipped unless `JMAPVAULT_IT_URL` and the admin credentials are set.

```sh
scripts/stalwart-test-server.sh start      # CONTAINER_BIN=docker to use docker
eval "$(scripts/stalwart-test-server.sh env)"
uv run pytest -m integration tests/integration -v
scripts/stalwart-test-server.sh stop
```

Each module seeds a fresh uniquely named user, so runs are independent and the
container can be reused. The server is reached through the published port on
127.0.0.1 (the container IP changes on restart), and `STALWART_PUBLIC_URL` makes
the JMAP session advertise plain-HTTP URLs on that address.
