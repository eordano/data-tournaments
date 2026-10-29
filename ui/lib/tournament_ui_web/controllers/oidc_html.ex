defmodule TournamentUiWeb.OidcHTML do
  @moduledoc "Signed-out landing: the one page an anonymous visitor sees, with the sign-in button."
  use TournamentUiWeb, :html

  attr :flash, :map, required: true
  attr :return_to, :string, required: true

  def sign_in(assigns) do
    ~H"""
    <div class="min-h-screen workspace flex flex-col">
      <Layouts.flash_group id="sign-in-flash" flash={@flash} />
      <div class="flex items-center justify-between gap-4 px-6 py-4 border-b app-hairline">
        <span class="text-sm font-semibold tracking-tight">Workflows</span>
      </div>
      <div class="flex-1 flex items-center justify-center px-6 py-12">
        <div class="panel p-8 w-full max-w-sm text-center space-y-4" id="sign-in-card">
          <h1 class="text-2xl font-semibold tracking-tight">Sign in</h1>
          <p class="text-sm opacity-60">
            Sign in to manage your projects.
          </p>
          <a
            href={~p"/auth/login?#{[return_to: @return_to]}"}
            class="block p-3"
            id="sign-in-button"
          >
            Sign in with {Keyword.get(Application.get_env(:tournament_ui, :oidc, []), :provider_label, "single sign-on")}
          </a>
        </div>
      </div>
    </div>
    """
  end
end
