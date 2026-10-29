defmodule TournamentUi.Accounts.ScopeTest do
  use ExUnit.Case, async: false

  alias TournamentUi.Accounts.Scope

  setup do
    original = Application.fetch_env!(:tournament_ui, :oidc)
    on_exit(fn -> Application.put_env(:tournament_ui, :oidc, original) end)
    %{oidc: original}
  end

  test "issuer and subject form a stable identity and establish a local session", %{
    oidc: oidc
  } do
    now = 1_800_000_000
    issuer = oidc[:issuer]
    client_id = oidc[:client_id]

    claims = %{
      "iss" => issuer,
      "sub" => "durable-subject",
      "aud" => client_id,
      "iat" => now,
      "exp" => now + 120,
      "preferred_username" => "first-name",
      "email" => "first@example.test"
    }

    assert {:ok, first} = Scope.from_verified_claims(claims, now)
    assert first.expires_at == now + 43_200

    assert {:ok, second} =
             Scope.from_verified_claims(
               %{claims | "preferred_username" => "renamed", "email" => "new@example.test"},
               now
             )

    assert first.actor_id == second.actor_id
    assert first.actor_id =~ "oidc:v1:"
    assert first.display_name == "first-name"
    assert second.display_name == "renamed"
  end

  test "legacy identity is an exact configured issuer and subject mapping", %{oidc: oidc} do
    now = 1_800_000_000
    issuer = oidc[:issuer]
    exact_sub = "keycloak-eordano-subject"

    Application.put_env(
      :tournament_ui,
      :oidc,
      Keyword.put(oidc, :legacy_actor_mappings, %{{issuer, exact_sub} => "eordano"})
    )

    base = %{
      "iss" => issuer,
      "aud" => oidc[:client_id],
      "iat" => now,
      "exp" => now + 60,
      "preferred_username" => "eordano"
    }

    assert {:ok, exact} = Scope.from_verified_claims(Map.put(base, "sub", exact_sub), now)
    assert exact.actor_id == "eordano"

    assert {:ok, same_name_other_subject} =
             Scope.from_verified_claims(Map.put(base, "sub", "different-subject"), now)

    refute same_name_other_subject.actor_id == "eordano"
  end

  test "wrong issuer, wrong audience, future iat, and expired token are rejected", %{oidc: oidc} do
    now = 1_800_000_000

    valid = %{
      "iss" => oidc[:issuer],
      "sub" => "subject",
      "aud" => oidc[:client_id],
      "iat" => now,
      "exp" => now + 60
    }

    assert {:error, _} = Scope.from_verified_claims(%{valid | "iss" => "https://evil.test"}, now)
    assert {:error, _} = Scope.from_verified_claims(%{valid | "aud" => "other-client"}, now)
    assert {:error, _} = Scope.from_verified_claims(%{valid | "iat" => now + 61}, now)
    assert {:error, _} = Scope.from_verified_claims(%{valid | "exp" => now}, now)
  end

  test "session actor is recomputed and expiry is enforced", %{oidc: oidc} do
    now = 1_800_000_000

    {:ok, scope} =
      Scope.from_verified_claims(
        %{
          "iss" => oidc[:issuer],
          "sub" => "subject",
          "aud" => oidc[:client_id],
          "iat" => now,
          "exp" => now + 60
        },
        now
      )

    session = Scope.to_session(scope)
    assert {:ok, _} = Scope.from_session(session, now)

    assert {:error, _} =
             session |> Map.put("actor_id", "forged-global-operator") |> Scope.from_session(now)

    assert {:error, _} = Scope.from_session(session, scope.expires_at)
  end
end
