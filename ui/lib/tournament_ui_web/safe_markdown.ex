defmodule TournamentUiWeb.SafeMarkdown do
  @moduledoc """
  Renders untrusted markdown to sanitized HTML by allowlist-filtering the Earmark AST (no extra
  sanitizer dependency; anything not permitted is stripped). Allowed: headings, paragraphs,
  lists, tables, code/pre, blockquotes, em/strong/del, hr/br, anchors. Anchors need `https://`
  or `mailto:` hrefs and get `rel="noopener noreferrer" target="_blank"`; other schemes unwrap
  to text. script/style/iframe/object/embed/form are dropped with their content, images are
  dropped entirely, unknown tags unwrap, and all text (raw HTML blocks included) is escaped.
  """

  @allowed_tags ~w(h1 h2 h3 h4 h5 h6 p ul ol li table thead tbody tr th td
                   code pre blockquote em strong del hr br a)

  @void_tags ~w(hr br)

  @drop_with_content ~w(script style iframe object embed form svg math
                        link meta base title noscript template textarea
                        select button input frame frameset applet)

  @doc "Sanitized `Phoenix.HTML.safe()` iodata, interpolable in HEEx without `raw/1`."
  @spec render(String.t() | nil) :: Phoenix.HTML.safe()
  def render(nil), do: {:safe, ""}

  def render(markdown) when is_binary(markdown) do
    ast =
      case EarmarkParser.as_ast(markdown) do
        {:ok, ast, _messages} -> ast
        {:error, ast, _messages} -> ast
      end

    {:safe, ast |> sanitize_nodes() |> Enum.map(&node_to_iodata/1)}
  end

  @doc """
  Defense-in-depth check for externally sourced link URLs (e.g. work-order
  link chips): only plain `https://` URLs are considered safe to href.
  """
  @spec safe_link?(term()) :: boolean()
  def safe_link?(url) when is_binary(url), do: String.starts_with?(url, "https://")
  def safe_link?(_), do: false

  defp sanitize_nodes(nodes) when is_list(nodes), do: Enum.flat_map(nodes, &sanitize_node/1)

  defp sanitize_node(text) when is_binary(text), do: [text]

  defp sanitize_node({tag, attrs, children, _meta}) when is_binary(tag) do
    tag = String.downcase(tag)

    cond do
      tag in @drop_with_content or tag == "img" ->
        []

      tag == "a" ->
        case safe_href(attrs) do
          {:ok, href} ->
            forced = [
              {"href", href},
              {"rel", "noopener noreferrer"},
              {"target", "_blank"}
            ]

            [{"a", forced, sanitize_nodes(children)}]

          :error ->
            sanitize_nodes(children)
        end

      tag in @allowed_tags ->
        [{tag, keep_attrs(tag, attrs), sanitize_nodes(children)}]

      true ->
        sanitize_nodes(children)
    end
  end

  defp sanitize_node(_), do: []

  defp safe_href(attrs) do
    case List.keyfind(attrs, "href", 0) do
      {"href", url} when is_binary(url) ->
        normalized = url |> String.trim() |> String.downcase()

        if String.starts_with?(normalized, "https://") or
             String.starts_with?(normalized, "mailto:") do
          {:ok, String.trim(url)}
        else
          :error
        end

      _ ->
        :error
    end
  end

  defp keep_attrs("code", attrs) do
    case List.keyfind(attrs, "class", 0) do
      {"class", class} when is_binary(class) ->
        if class =~ ~r/\A[a-zA-Z0-9_+\-]{1,40}\z/, do: [{"class", class}], else: []

      _ ->
        []
    end
  end

  defp keep_attrs(cell, attrs) when cell in ["th", "td"] do
    case List.keyfind(attrs, "style", 0) do
      {"style", style} when is_binary(style) ->
        if style =~ ~r/\Atext-align:\s*(left|right|center);?\z/,
          do: [{"style", style}],
          else: []

      _ ->
        []
    end
  end

  defp keep_attrs(_tag, _attrs), do: []

  defp node_to_iodata(text) when is_binary(text), do: Plug.HTML.html_escape_to_iodata(text)

  defp node_to_iodata({tag, attrs, _children}) when tag in @void_tags do
    ["<", tag, attrs_to_iodata(attrs), "/>"]
  end

  defp node_to_iodata({tag, attrs, children}) do
    [
      "<",
      tag,
      attrs_to_iodata(attrs),
      ">",
      Enum.map(children, &node_to_iodata/1),
      "</",
      tag,
      ">"
    ]
  end

  defp attrs_to_iodata(attrs) do
    Enum.map(attrs, fn {name, value} ->
      [" ", name, "=\"", Plug.HTML.html_escape_to_iodata(value), "\""]
    end)
  end
end
