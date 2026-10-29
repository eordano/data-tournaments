defmodule TournamentUiWeb.UserAuthTest do
  use TournamentUiWeb.ConnCase, async: false
  import Phoenix.LiveViewTest

  @tag :unauthenticated
  test "anonymous browser and API requests are refused while health stays public", %{conn: conn} do
    browser = get(conn, "/projects?project=js-sdk-toolchain")

    assert redirected_to(browser) ==
             "/auth/login?return_to=%2Fprojects%3Fproject%3Djs-sdk-toolchain"

    assert get(Phoenix.ConnTest.build_conn(), "/health").status == 200

    api =
      Phoenix.ConnTest.build_conn()
      |> put_req_header("accept", "application/json")
      |> get("/api/judgements/export")

    assert api.status in [302, 401]
  end

  test "authenticated live routes receive current_scope", %{conn: conn} do
    {:ok, view, _html} = live(conn, "/projects")
    assert view.module == TournamentUiWeb.FlowLive
  end

  @tag :unauthenticated
  test "expired and forged principals cannot enter a live route", %{conn: conn} do
    now = System.system_time(:second)
    oidc = Application.fetch_env!(:tournament_ui, :oidc)

    expired = %{
      "issuer" => oidc[:issuer],
      "subject" => "test:alice",
      "actor_id" => "alice",
      "identity_source" => "oidc:#{oidc[:issuer]}",
      "expires_at" => now
    }

    expired_conn = Plug.Test.init_test_session(conn, oidc_principal: expired)
    assert redirected_to(get(expired_conn, "/projects")) =~ "/auth/login"

    forged = %{expired | "actor_id" => "global-service-owner", "expires_at" => now + 60}

    forged_conn =
      Plug.Test.init_test_session(Phoenix.ConnTest.build_conn(), oidc_principal: forged)

    assert redirected_to(get(forged_conn, "/projects")) =~ "/auth/login"
  end
end
