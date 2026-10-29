defmodule TournamentUi.CampaignPrincipalTest do
  use ExUnit.Case, async: false

  alias TournamentUi.Accounts.Scope
  alias TournamentUi.CampaignLoopCli
  alias TournamentUi.CampaignPrincipal
  alias TournamentUi.CampaignsCli

  test "verified OIDC actor receives only the role in the supplied campaign ledger" do
    collaborators = [
      %{user_id: "alice", role: "owner"},
      %{user_id: "bob", role: "viewer"}
    ]

    scope = %Scope{
      actor_id: "bob",
      issuer: "https://issuer.test",
      subject: "stable-subject",
      identity_source: "oidc:https://issuer.test",
      expires_at: System.system_time(:second) + 60
    }

    principal = CampaignPrincipal.resolve(scope, "js-sdk", collaborators)

    assert principal == %{
             actor: "bob",
             role: "viewer",
             identity_source: "oidc:https://issuer.test"
           }

    assert CampaignPrincipal.allowed?(principal, :member)
    refute CampaignPrincipal.allowed?(principal, :manage)
    refute CampaignPrincipal.allowed?(principal, :owner)

    assert CampaignPrincipal.resolve(%{scope | actor_id: "alice"}, "other", collaborators).role ==
             "owner"

    assert is_nil(
             CampaignPrincipal.resolve(
               %{scope | actor_id: "mallory"},
               "js-sdk",
               collaborators
             )
           )
  end

  test "anonymous CLI calls explicitly remove inherited service identity" do
    root = System.tmp_dir!()
    stub = Path.join(root, "campaign-principal-#{System.unique_integer([:positive])}.sh")

    File.write!(stub, """
    #!/bin/sh
    printf '%s|%s\n' "${DT_OPERATOR-unset}" "${DT_IDENTITY_SOURCE-unset}"
    """)

    File.chmod!(stub, 0o755)
    prior_loop = System.get_env("CAMPAIGN_LOOP_CLI_CMD")
    prior_campaigns = System.get_env("CAMPAIGNS_CLI_CMD")
    prior_operator = System.get_env("DT_OPERATOR")
    prior_source = System.get_env("DT_IDENTITY_SOURCE")

    on_exit(fn ->
      File.rm(stub)
      restore_env("CAMPAIGN_LOOP_CLI_CMD", prior_loop)
      restore_env("CAMPAIGNS_CLI_CMD", prior_campaigns)
      restore_env("DT_OPERATOR", prior_operator)
      restore_env("DT_IDENTITY_SOURCE", prior_source)
    end)

    System.put_env("CAMPAIGN_LOOP_CLI_CMD", stub)
    System.put_env("CAMPAIGNS_CLI_CMD", stub)
    System.put_env("DT_OPERATOR", "service-owner")
    System.put_env("DT_IDENTITY_SOURCE", "systemd:service")

    assert CampaignLoopCli.run(["probe"]) == {:ok, "unset|unset\n"}

    assert CampaignsCli.run(["probe"], actor: nil, identity_source: nil) ==
             {"unset|unset\n", 0}

    assert CampaignLoopCli.run(["probe"],
             actor: "alice",
             identity_source: "campaign_session"
           ) == {:ok, "alice|campaign_session\n"}
  end

  defp restore_env(name, nil), do: System.delete_env(name)
  defp restore_env(name, value), do: System.put_env(name, value)
end
