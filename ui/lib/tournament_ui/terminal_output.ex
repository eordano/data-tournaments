defmodule TournamentUi.TerminalOutput do
  @moduledoc "Render terminal SGR styling as escaped text, never executable terminal or HTML output."

  @colors ~w(#000000 #cd3131 #0dbc79 #e5e510 #2472c8 #bc3fbc #11a8cd #e5e5e5 #666666 #f14c4c #23d18b #f5f543 #3b8eea #d670d6 #29b8db #ffffff)
  @foreground "#dce6f0"
  @background "#101820"

  def normalize(text) do
    text
    |> String.replace("^[", "\e")
    |> String.replace(~r/\e(?:\]|P).*?(?:\e\\|\a)/s, "")
    |> String.replace(~r/\e\[[0-?]*[ -\/]*[@-~]/, fn sequence ->
      if Regex.match?(~r/^\e\[[0-9;:]*m$/, sequence), do: sequence, else: ""
    end)
    |> String.replace(~r/\e[78c]|\^M|\r/, "")
    |> String.replace(~r/�+/, "")
    |> String.replace(~r/\e(?:\[[0-?]*[ -\/]*|(?:\]|P)[^\a]*)?$/s, "")
    |> String.replace(~r/\e(?!\[[0-9;:]*m)/, "")
    |> String.replace(~r/[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f]/, "")
  end

  def parse(text, initial \\ %{}) do
    text
    |> normalize()
    |> String.split(~r/\e\[[0-9;:]*m/, include_captures: true, trim: true)
    |> Enum.map_reduce(initial, fn
      "\e[" <> code, state ->
        parameters =
          code
          |> String.trim_trailing("m")
          |> String.replace([":2::", ":2:0:"], ";2;")
          |> String.replace(":", ";")
          |> String.split(";")
          |> Enum.map(fn
            "" -> 0
            value when byte_size(value) <= 3 -> String.to_integer(value)
            _ -> -1
          end)

        {nil, apply_codes(parameters, state)}

      text, state ->
        {%{text: String.replace(text, "[0m", ""), style: css(state)}, state}
    end)
    |> then(fn {segments, state} -> {Enum.reject(segments, &is_nil/1), state} end)
  end

  def render(segments, limit \\ :infinity) do
    {html, _} =
      Enum.map_reduce(segments, limit, fn segment, remaining ->
        text =
          if remaining == :infinity,
            do: segment.text,
            else: String.slice(segment.text, 0, remaining)

        left =
          if remaining == :infinity, do: remaining, else: max(0, remaining - String.length(text))

        escaped = text |> Phoenix.HTML.html_escape() |> Phoenix.HTML.Safe.to_iodata()
        # Style contains only the fixed properties and validated numeric colors below.
        node =
          if text == "",
            do: [],
            else: ["<span style=\"", segment.style, "\">", escaped, "</span>"]

        {node, left}
      end)

    {:safe, html}
  end

  defp apply_codes([], state), do: state

  defp apply_codes([mode, 2, r, g, b | rest], state) when mode in [38, 48] do
    state =
      if Enum.all?([r, g, b], &(&1 in 0..255)),
        do: Map.put(state, color_key(mode), rgb(r, g, b)),
        else: state

    apply_codes(rest, state)
  end

  defp apply_codes([mode, 5, n | rest], state) when mode in [38, 48] do
    state = if n in 0..255, do: Map.put(state, color_key(mode), indexed(n)), else: state
    apply_codes(rest, state)
  end

  defp apply_codes([code | rest], state) do
    state =
      case code do
        0 -> %{}
        1 -> Map.put(state, :bold, true)
        2 -> Map.put(state, :dim, true)
        3 -> Map.put(state, :italic, true)
        4 -> Map.put(state, :underline, true)
        7 -> Map.put(state, :inverse, true)
        9 -> Map.put(state, :strike, true)
        22 -> Map.drop(state, [:bold, :dim])
        23 -> Map.delete(state, :italic)
        24 -> Map.delete(state, :underline)
        27 -> Map.delete(state, :inverse)
        29 -> Map.delete(state, :strike)
        39 -> Map.delete(state, :fg)
        49 -> Map.delete(state, :bg)
        n when n in 30..37 -> Map.put(state, :fg, indexed(n - 30))
        n when n in 40..47 -> Map.put(state, :bg, indexed(n - 40))
        n when n in 90..97 -> Map.put(state, :fg, indexed(n - 90 + 8))
        n when n in 100..107 -> Map.put(state, :bg, indexed(n - 100 + 8))
        _ -> state
      end

    apply_codes(rest, state)
  end

  defp color_key(38), do: :fg
  defp color_key(48), do: :bg
  defp rgb(r, g, b), do: "rgb(#{r}, #{g}, #{b})"
  defp indexed(n) when n < 16, do: Enum.at(@colors, n)

  defp indexed(n) when n >= 232,
    do: rgb(8 + (n - 232) * 10, 8 + (n - 232) * 10, 8 + (n - 232) * 10)

  defp indexed(n) do
    n = n - 16
    level = fn value -> if value == 0, do: 0, else: 55 + value * 40 end
    rgb(level.(div(n, 36)), level.(div(rem(n, 36), 6)), level.(rem(n, 6)))
  end

  defp css(state) do
    {fg, bg} =
      if state[:inverse],
        do: {state[:bg] || @background, state[:fg] || @foreground},
        else: {state[:fg], state[:bg]}

    decorations =
      Enum.filter(
        [if(state[:underline], do: "underline"), if(state[:strike], do: "line-through")],
        & &1
      )

    [
      if(fg, do: "color:#{fg}"),
      if(bg, do: "background-color:#{bg}"),
      if(state[:bold], do: "font-weight:700"),
      if(state[:dim], do: "opacity:0.65"),
      if(state[:italic], do: "font-style:italic"),
      if(decorations != [], do: "text-decoration:" <> Enum.join(decorations, " "))
    ]
    |> Enum.filter(& &1)
    |> Enum.join(";")
  end
end
