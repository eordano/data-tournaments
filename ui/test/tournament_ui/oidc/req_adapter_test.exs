defmodule TournamentUi.Oidc.ReqAdapterTest do
  use ExUnit.Case, async: false

  alias TournamentUi.Oidc.ReqAdapter

  setup do
    issuer = "https://oidc.test/realms/master"
    jwk = JOSE.JWK.generate_key({:rsa, 2048})

    original = Application.get_env(:tournament_ui, :oidc_test_provider)

    Application.put_env(:tournament_ui, :oidc_test_provider, %{
      issuer: issuer,
      test_pid: self(),
      jwk: jwk,
      alg: "RS256",
      client_secret: String.duplicate("s", 32),
      claims: %{}
    })

    on_exit(fn ->
      if original,
        do: Application.put_env(:tournament_ui, :oidc_test_provider, original),
        else: Application.delete_env(:tournament_ui, :oidc_test_provider)
    end)

    %{issuer: issuer}
  end

  test "returns Assent-shaped lowercase response headers and a raw bounded body", %{
    issuer: issuer
  } do
    assert {:ok, response} =
             ReqAdapter.request(
               :get,
               issuer <> "/.well-known/openid-configuration",
               nil,
               [],
               issuer: issuer,
               plug: TournamentUi.TestOidcProvider
             )

    assert response.status == 200
    assert {"content-type", content_type} = List.keyfind(response.headers, "content-type", 0)
    assert content_type =~ "application/json"
    assert is_binary(response.body)
    assert Jason.decode!(response.body)["issuer"] == issuer
  end

  test "refuses cross-origin, cleartext, userinfo, and sibling-realm endpoints", %{issuer: issuer} do
    for url <- [
          "https://evil.test/realms/master/protocol/openid-connect/token",
          "http://oidc.test/realms/master/protocol/openid-connect/token",
          "https://mallory@oidc.test/realms/master/protocol/openid-connect/token",
          "https://oidc.test/realms/other/protocol/openid-connect/token"
        ] do
      assert {:error, "OIDC endpoint is outside the configured issuer boundary"} =
               ReqAdapter.request(:get, url, nil, [],
                 issuer: issuer,
                 plug: TournamentUi.TestOidcProvider
               )
    end
  end
end
