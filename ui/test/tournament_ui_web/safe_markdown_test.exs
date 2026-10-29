defmodule TournamentUiWeb.SafeMarkdownTest do
  use ExUnit.Case, async: true

  alias TournamentUiWeb.SafeMarkdown

  defp render(md), do: md |> SafeMarkdown.render() |> Phoenix.HTML.safe_to_string()

  describe "injection is neutralized" do
    test "scheme check is case/whitespace insensitive" do
      html = render("[j](JaVaScRiPt:alert(1)) [ok]( HTTPS://example.com )")

      refute html =~ "avascript"
      assert html =~ ~s(href="HTTPS://example.com")
    end

    test "event-handler attributes are stripped from raw HTML blocks" do
      html = render("<div onclick=\"steal()\" onmouseover=\"x\">content</div>")

      refute html =~ "onclick"
      refute html =~ "onmouseover"
      assert html =~ "content"
    end

    test "event handlers and disallowed attrs are stripped from allowed tags" do
      html = render(~s(<p onclick="x" style="position:fixed" id="a">text</p>))

      refute html =~ "onclick"
      refute html =~ "position:fixed"
      refute html =~ ~s(id=")
      assert html =~ "text"
    end

    test "iframe/object/embed/form/style are dropped with content" do
      md = """
      keep me

      <iframe src="https://evil.example"></iframe>

      <object data="x"></object>

      <embed src="x">

      <form action="https://evil.example"><input name="pw"></form>

      <style>body { display: none }</style>
      """

      html = render(md)

      for tag <- ~w(iframe object embed form style input) do
        refute html =~ "<#{tag}", "expected no <#{tag}> in output"
      end

      refute html =~ "evil.example"
      refute html =~ "display: none"
      assert html =~ "keep me"
    end

    test "anchors never keep extra attributes and always force rel" do
      html = render(~s(<a href="https://ok.example" onclick="x" target="_top">go</a>))

      assert html =~ ~s(href="https://ok.example")
      assert html =~ ~s(rel="noopener noreferrer")
      assert html =~ ~s(target="_blank")
      refute html =~ "onclick"
      refute html =~ "_top"
    end
  end

  describe "safe_link?/1" do
    test "accepts only https URLs" do
      assert SafeMarkdown.safe_link?("https://github.com/x/y")
      refute SafeMarkdown.safe_link?("http://github.com/x/y")
      refute SafeMarkdown.safe_link?("javascript:alert(1)")
      refute SafeMarkdown.safe_link?("data:text/html,x")
      refute SafeMarkdown.safe_link?(nil)
      refute SafeMarkdown.safe_link?(%{})
    end
  end
end
