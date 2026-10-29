defmodule TournamentUi.Oidc.ReqAdapter do
  @moduledoc """
  Assent HTTP adapter with a deliberately narrow OIDC network boundary.

  Discovery, token exchange, and JWKS rotation may only contact the configured issuer's
  HTTPS origin and realm path. Redirects and retries are disabled and responses are bounded.
  """

  @behaviour Assent.HTTPAdapter
  alias Assent.HTTPAdapter.HTTPResponse

  @max_response_bytes 1_048_576

  @impl true
  def request(method, url, body, headers, opts \\ []) do
    issuer = Keyword.fetch!(opts, :issuer)

    with :ok <- allowed_url(url, issuer),
         {:ok, response} <- request_with_req(method, url, body, headers, opts),
         :ok <- bounded_body(response.body) do
      normalized = Req.Response.to_map(response)

      {:ok,
       %HTTPResponse{
         status: normalized.status,
         headers: normalized.headers,
         body: normalized.body
       }}
    end
  rescue
    error -> {:error, error}
  end

  defp request_with_req(method, url, body, headers, opts) do
    req_opts = [
      method: method,
      url: url,
      headers: headers ++ [Assent.HTTPAdapter.user_agent_header()],
      body: body || "",
      redirect: false,
      retry: false,
      decode_body: false,
      receive_timeout: 5_000,
      request_timeout: 8_000,
      connect_options: [timeout: 3_000]
    ]

    req_opts =
      case Keyword.get(opts, :plug) do
        nil -> req_opts
        plug -> Keyword.put(req_opts, :plug, plug)
      end

    Req.request(req_opts)
  end

  defp allowed_url(url, issuer) do
    requested = URI.parse(url)
    allowed = URI.parse(issuer)
    prefix = String.trim_trailing(allowed.path || "", "/")
    path = requested.path || ""

    if requested.scheme == "https" and requested.host == allowed.host and
         effective_port(requested) == effective_port(allowed) and requested.userinfo == nil and
         (path == prefix or String.starts_with?(path, prefix <> "/")) do
      :ok
    else
      {:error, "OIDC endpoint is outside the configured issuer boundary"}
    end
  end

  defp effective_port(%URI{port: port}) when is_integer(port), do: port
  defp effective_port(%URI{scheme: "https"}), do: 443
  defp effective_port(_), do: nil

  defp bounded_body(body) when is_binary(body) and byte_size(body) <= @max_response_bytes, do: :ok
  defp bounded_body(_), do: {:error, "OIDC response exceeded the one-megabyte limit"}
end
