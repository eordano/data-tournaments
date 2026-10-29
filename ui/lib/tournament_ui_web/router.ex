defmodule TournamentUiWeb.Router do
  use TournamentUiWeb, :router
  import TournamentUiWeb.UserAuth

  if Application.compile_env(:tournament_ui, :mock_oidc, false) do
    forward("/dev/oidc", TournamentUi.MockOidc)
  end

  pipeline :browser do
    plug(:accepts, ["html"])
    plug(:fetch_session)
    plug(:fetch_live_flash)
    plug(:put_root_layout, html: {TournamentUiWeb.Layouts, :root})
    plug(:protect_from_forgery)
    plug(:put_secure_browser_headers)
    plug(:fetch_current_scope)
  end

  pipeline :authenticated_user do
    plug(:require_authenticated_user)
  end

  pipeline :api do
    plug(:accepts, ["json"])
    plug(:fetch_session)
    plug(:fetch_current_scope)
    plug(:require_authenticated_user)
  end

  scope "/", TournamentUiWeb do
    pipe_through(:browser)

    get("/health", HealthController, :show)
    get("/auth/login", OidcController, :login)
    get("/auth/callback", OidcController, :callback)
    delete("/auth/logout", OidcController, :logout)
  end

  scope "/", TournamentUiWeb do
    pipe_through([:browser, :authenticated_user])

    live_session :authenticated,
      on_mount: [{TournamentUiWeb.UserAuth, :require_authenticated}] do
      live("/", FlowLive, :projects)
      live("/projects", FlowLive, :projects)
      live("/projects/:project", FlowLive, :project)
      live("/campaigns/:name", FlowLive, :campaign)
      live("/campaigns/:name/implementations", FlowLive, :campaign)
      live("/campaigns/:name/work-orders/:order", FlowLive, :order)
    end
  end

  scope "/api", TournamentUiWeb do
    pipe_through(:api)

    get("/judgements/export", JudgementExportController, :export)
  end
end
