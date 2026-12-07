"""Combined SMS webhook + consent FastAPI entry point for systemd."""

from __future__ import annotations

import uvicorn

from engine.consent_endpoint import ConsentEndpointConfig, install_consent_endpoint
from engine.desk import install_desk
from engine.sms_gateway import create_app_from_env

app = create_app_from_env()
install_consent_endpoint(
    app,
    config=ConsentEndpointConfig.from_env(),
    ledger=app.state.gateway.ledger,
)
install_desk(app)  # read-only /desk page, token in DESK_TOKEN


def main() -> None:
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=8107,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        access_log=False,
    )


if __name__ == "__main__":
    main()
