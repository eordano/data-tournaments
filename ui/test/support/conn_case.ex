defmodule TournamentUiWeb.ConnCase do
  @moduledoc """
  This module defines the test case to be used by
  tests that require setting up a connection.

  Such tests rely on `Phoenix.ConnTest` and also
  import other functionality to make it easier
  to build common data structures and query the data layer.

  Finally, if the test case interacts with the database,
  we enable the SQL sandbox, so changes done to the database
  are reverted at the end of every test. If you are using
  PostgreSQL, you can even run database tests asynchronously
  by setting `use TournamentUiWeb.ConnCase, async: true`, although
  this option is not recommended for other databases.
  """

  use ExUnit.CaseTemplate

  using do
    quote do
      @endpoint TournamentUiWeb.Endpoint

      use TournamentUiWeb, :verified_routes

      import Plug.Conn
      import Phoenix.ConnTest
      import TournamentUiWeb.ConnCase
    end
  end

  setup tags do
    conn = Phoenix.ConnTest.build_conn()

    if tags[:unauthenticated] do
      {:ok, conn: conn}
    else
      {:ok, conn: log_in_test_user(conn)}
    end
  end

  def log_in_test_user(conn, actor \\ "test-user", expires_at \\ nil) do
    oidc = Application.fetch_env!(:tournament_ui, :oidc)
    issuer = Keyword.fetch!(oidc, :issuer)
    now = System.system_time(:second)

    {:ok, scope} =
      TournamentUi.Accounts.Scope.from_verified_claims(
        %{
          "iss" => issuer,
          "sub" => "test:#{actor}",
          "aud" => Keyword.fetch!(oidc, :client_id),
          "iat" => now,
          "exp" => expires_at || now + 3_600,
          "name" => actor
        },
        now
      )

    Plug.Test.init_test_session(conn,
      oidc_principal: TournamentUi.Accounts.Scope.to_session(scope)
    )
  end
end
