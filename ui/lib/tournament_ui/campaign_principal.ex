defmodule TournamentUi.CampaignPrincipal do
  @moduledoc """
  Resolves a browser campaign principal only from a verified OIDC scope and the campaign's
  current member ledger. OIDC authenticates the actor; the local ledger authorizes the role.
  """

  alias TournamentUi.Accounts.Scope

  @roles ~w(owner editor reviewer viewer)

  def resolve(%Scope{actor_id: actor, identity_source: source}, _campaign, collaborators)
      when is_binary(actor) and actor != "" and is_list(collaborators) do
    case Enum.find(collaborators, &(&1.user_id == actor && &1.role in @roles)) do
      nil -> nil
      member -> %{actor: actor, role: member.role, identity_source: source}
    end
  end

  def resolve(_, _, _), do: nil

  def allowed?(%{role: role}, :member), do: role in @roles
  def allowed?(%{role: role}, :manage), do: role in ~w(owner editor)
  def allowed?(%{role: role}, :review), do: role in ~w(owner editor reviewer)
  def allowed?(%{role: "owner"}, :owner), do: true
  def allowed?(_, _), do: false
end
