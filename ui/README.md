# TournamentUi

To start your Phoenix server:

* Run `mix setup` to install and setup dependencies
* Start Phoenix endpoint with `mix phx.server` or inside IEx with `iex -S mix phx.server`

Now you can visit [`localhost:4000`](http://localhost:4000) from your browser.

Ready to run in production? Please [check our deployment guides](https://hexdocs.pm/phoenix/deployment.html).

## Learn more

* Official website: https://www.phoenixframework.org/
* Guides: https://hexdocs.pm/phoenix/overview.html
* Docs: https://hexdocs.pm/phoenix
* Forum: https://elixirforum.com/c/phoenix-forum
* Source: https://github.com/phoenixframework/phoenix

## Local UI with mock login

Run `DT_MOCK_OIDC=1 PORT=4174 mix phx.server` from `ui/`, then open
http://localhost:4174/campaigns. Login automatically uses **Mock developer
(local preview)** and exercises the normal code flow, PKCE, signed ID token,
and encrypted session. No real identity-provider account or secret is needed.
Use a separate `DATA_TOURNAMENTS_HOME` for preview data.

Mock mode binds only to loopback even if `PHX_LISTEN_ALL` is set. Its provider
is compiled only in development/test; production releases retain real OIDC.
Restart the dev server after changing `DT_MOCK_OIDC`.
