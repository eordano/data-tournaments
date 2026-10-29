defmodule TournamentUi.Accounts.Scope do
  @moduledoc """
  Verified browser identity carried by the encrypted Phoenix session.

  OIDC authenticates a person. Local ledgers still decide what that person may do.
  The durable identity is the exact issuer/subject pair; profile claims are display-only.
  """

  @enforce_keys [:actor_id, :issuer, :subject, :identity_source, :expires_at]
  defstruct [:actor_id, :issuer, :subject, :display_name, :email, :identity_source, :expires_at]

  @type t :: %__MODULE__{
          actor_id: binary(),
          issuer: binary(),
          subject: binary(),
          display_name: binary() | nil,
          email: binary() | nil,
          identity_source: binary(),
          expires_at: integer()
        }

  @session_keys ~w(actor_id issuer subject display_name email identity_source expires_at)

  @spec from_verified_claims(map(), integer()) :: {:ok, t()} | {:error, binary()}
  def from_verified_claims(claims, now \\ System.system_time(:second)) when is_map(claims) do
    oidc = Application.fetch_env!(:tournament_ui, :oidc)
    expected_issuer = Keyword.fetch!(oidc, :issuer)
    client_id = Keyword.fetch!(oidc, :client_id)

    with {:ok, issuer} <- required_binary(claims, "iss"),
         true <- issuer == expected_issuer || {:error, "unexpected OIDC issuer"},
         {:ok, subject} <- required_binary(claims, "sub"),
         :ok <- validate_audience(claims, client_id),
         :ok <- validate_time_claims(claims, now),
         {:ok, identity_source} <- verified_identity_source(issuer, subject) do
      expires_at = now + Keyword.fetch!(oidc, :session_ttl_seconds)
      actor_id = actor_id(issuer, subject, oidc)

      with true <- valid_actor_id?(actor_id) || {:error, "invalid mapped OIDC actor"} do
        {:ok,
         %__MODULE__{
           actor_id: actor_id,
           issuer: issuer,
           subject: subject,
           display_name: display_name(claims),
           email: optional_binary(claims, "email"),
           identity_source: identity_source,
           expires_at: expires_at
         }}
      end
    else
      {:error, _reason} = error -> error
      false -> {:error, "invalid OIDC claims"}
    end
  end

  @spec from_session(term(), integer()) :: {:ok, t()} | {:error, binary()}
  def from_session(session, now \\ System.system_time(:second))

  def from_session(session, now) when is_map(session) do
    oidc = Application.fetch_env!(:tournament_ui, :oidc)

    with {:ok, issuer} <- required_binary(session, "issuer"),
         true <- issuer == Keyword.fetch!(oidc, :issuer) || {:error, "unexpected OIDC issuer"},
         {:ok, subject} <- required_binary(session, "subject"),
         {:ok, stored_actor} <- required_binary(session, "actor_id"),
         true <- valid_actor_id?(stored_actor) || {:error, "invalid OIDC actor"},
         {:ok, identity_source} <- verified_identity_source(issuer, subject),
         true <-
           stored_actor == actor_id(issuer, subject, oidc) || {:error, "invalid OIDC actor"},
         expires_at when is_integer(expires_at) <- value(session, "expires_at"),
         true <- expires_at > now || {:error, "OIDC session expired"} do
      {:ok,
       %__MODULE__{
         actor_id: stored_actor,
         issuer: issuer,
         subject: subject,
         display_name: optional_binary(session, "display_name"),
         email: optional_binary(session, "email"),
         identity_source: identity_source,
         expires_at: expires_at
       }}
    else
      {:error, _reason} = error -> error
      _ -> {:error, "invalid OIDC session"}
    end
  end

  def from_session(_, _), do: {:error, "invalid OIDC session"}

  @spec to_session(t()) :: map()
  def to_session(%__MODULE__{} = scope) do
    scope
    |> Map.from_struct()
    |> Map.take(Enum.map(@session_keys, &String.to_existing_atom/1))
    |> Map.new(fn {key, value} -> {Atom.to_string(key), value} end)
  end

  @spec command_env(t()) :: [{binary(), binary()}]
  def command_env(%__MODULE__{actor_id: actor, identity_source: source}) do
    [{"DT_OPERATOR", actor}, {"DT_IDENTITY_SOURCE", source}]
  end

  defp actor_id(issuer, subject, oidc) do
    mappings = Keyword.get(oidc, :legacy_actor_mappings, %{})

    Map.get_lazy(mappings, {issuer, subject}, fn ->
      digest = :crypto.hash(:sha256, issuer <> <<0>> <> subject)
      "oidc:v1:" <> Base.url_encode64(digest, padding: false)
    end)
  end

  defp valid_actor_id?(actor), do: is_binary(actor) and byte_size(actor) in 1..1024

  defp verified_identity_source(issuer, subject) do
    source = "oidc:" <> Jason.encode!([issuer, subject])

    if byte_size(source) <= 256,
      do: {:ok, source},
      else: {:error, "OIDC issuer and subject are too long for audited provenance"}
  end

  defp validate_audience(claims, client_id) do
    audiences =
      case value(claims, "aud") do
        audience when is_binary(audience) -> [audience]
        audiences when is_list(audiences) -> audiences
        _ -> []
      end

    azp = value(claims, "azp")

    cond do
      client_id not in audiences -> {:error, "OIDC audience does not include this client"}
      length(audiences) > 1 and azp != client_id -> {:error, "OIDC authorized party is invalid"}
      is_binary(azp) and azp != client_id -> {:error, "OIDC authorized party is invalid"}
      true -> :ok
    end
  end

  defp validate_time_claims(claims, now) do
    exp = value(claims, "exp")
    iat = value(claims, "iat")

    cond do
      not is_integer(exp) or exp <= now -> {:error, "OIDC token expired"}
      not is_integer(iat) -> {:error, "OIDC token has no valid issued-at time"}
      iat > now + 60 -> {:error, "OIDC token was issued in the future"}
      true -> :ok
    end
  end

  defp display_name(claims) do
    optional_binary(claims, "name") || optional_binary(claims, "preferred_username")
  end

  defp required_binary(map, key) do
    case optional_binary(map, key) do
      nil -> {:error, "OIDC claim #{key} is missing"}
      found -> {:ok, found}
    end
  end

  defp optional_binary(map, key) do
    case value(map, key) do
      found when is_binary(found) and byte_size(found) in 1..1024 -> found
      _ -> nil
    end
  end

  defp value(map, key) do
    case Map.fetch(map, key) do
      {:ok, found} -> found
      :error -> Map.get(map, atom_key(key))
    end
  end

  defp atom_key("actor_id"), do: :actor_id
  defp atom_key("issuer"), do: :issuer
  defp atom_key("subject"), do: :subject
  defp atom_key("display_name"), do: :display_name
  defp atom_key("email"), do: :email
  defp atom_key("identity_source"), do: :identity_source
  defp atom_key("expires_at"), do: :expires_at
  defp atom_key("iss"), do: :iss
  defp atom_key("sub"), do: :sub
  defp atom_key("aud"), do: :aud
  defp atom_key("azp"), do: :azp
  defp atom_key("exp"), do: :exp
  defp atom_key("iat"), do: :iat
  defp atom_key("name"), do: :name
  defp atom_key("preferred_username"), do: :preferred_username
  defp atom_key(_), do: nil
end
