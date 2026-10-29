Phoenix web application.

## Project
- Run `mix precommit` when done with all changes and fix any pending issues.
- Use `:req` (`Req`) for HTTP requests. Avoid `:httpoison`, `:tesla`, and `:httpc`.

## Phoenix v1.8
- Always begin LiveView templates with this app's workspace shell `<.workspace_page current={...} flash={@flash} ...>` from `CoreComponents`. There is no `Layouts.app/1` in this app.
- Always pass `flash={@flash}` to the shell: it declares `attr :flash, required: true`, and omitting it fails `mix precommit` via `--warnings-as-errors`.
- `TournamentUiWeb.Layouts` is aliased in `tournament_ui_web.ex`; do not alias it again.
- An error about a missing `current_scope` assign means the route is outside the router's `live_session :authenticated`. Always fix it by moving the route into that `live_session`.
- You are forbidden from calling `<.flash_group>` outside `layouts.ex` (Phoenix v1.8 moved it to `Layouts`).
- There is no icon component. Never use `Heroicons` modules or similar.
- Always use the imported `<.input>` component from `core_components.ex` for form inputs when available.
- Overriding `<.input class="...">` drops every default class; custom classes must fully style the input.

## JS and CSS
- Use Tailwind CSS classes and custom CSS rules.
- Tailwind v4 needs no `tailwind.config.js`. Always keep this import syntax in `app.css`:

      @import "tailwindcss" source(none);
      @source "../css";
      @source "../js";
      @source "../../lib/tournament_ui_web";

- Never use `@apply` in raw CSS.
- Always write your own Tailwind-based components; do not use daisyUI.
- Only the `app.js` and `app.css` bundles are supported. Never reference an external vendored script `src` or link `href` in layouts; import vendor deps into `app.js`/`app.css`.

## UI/UX
- Polished, responsive interfaces: subtle micro-interactions (hover effects, smooth transitions), clean typography, spacing and layout balance, loading states.

## Elixir
- Lists do not support index access (`mylist[i]` is invalid). Always use `Enum.at`, pattern matching, or `List`.
- Variables are immutable but rebindable. Bind the result of `if`/`case`/`cond` to a variable; a rebind inside the block is lost:

      socket =
        if connected?(socket) do
          assign(socket, :val, val)
        end

- Never nest multiple modules in one file.
- Never use map access syntax (`changeset[:field]`) on structs. Access fields directly (`my_struct.field`) or via struct APIs (`Ecto.Changeset.get_field/2`).
- Use the standard library (`Time`, `Date`, `DateTime`, `Calendar`) for date/time. Never install additional dependencies unless asked, except `date_time_parser` for date/time parsing.
- Don't use `String.to_atom/1` on user input (memory leak).
- Predicate names end in `?` and never start with `is_` (reserved for guards).
- `DynamicSupervisor` and `Registry` need names in the child spec: `{DynamicSupervisor, name: MyApp.MyDynamicSup}`, then `DynamicSupervisor.start_child(MyApp.MyDynamicSup, child_spec)`.
- Use `Task.async_stream(collection, callback, options)` for concurrent enumeration with back-pressure, usually with `timeout: :infinity`.

## Mix
- Read task docs before use: `mix help task_name`.
- Debug failures with `mix test test/my_test.exs` or `mix test --failed`.
- Avoid `mix deps.clean --all`; it is almost never needed.

## Tests
- Always use `start_supervised!/1` to start processes in tests.
- Avoid `Process.sleep/1` and `Process.alive?/1` in tests.
- To wait for a process to finish, always use `Process.monitor/1` and assert on the DOWN message:

      ref = Process.monitor(pid)
      assert_receive {:DOWN, ^ref, :process, ^pid, :normal}

- To synchronize before the next call, always use `_ = :sys.get_state/1`.

## Phoenix
- Router `scope` blocks take an alias that is prefixed to every route inside. Never add your own `alias` for route definitions: in `scope "/admin", AppWeb.Admin do ... live "/users", UserLive, :index end` the route points to `AppWeb.Admin.UserLive`.
- `Phoenix.View` is no longer included; don't use it.

## Phoenix HTML (HEEx)
- Always use `~H` or `.html.heex`. Never use `~E`.
- Always use `Phoenix.Component.form/1` and `Phoenix.Component.inputs_for/1`. Never use `Phoenix.HTML.form_for` or `Phoenix.HTML.inputs_for`.
- Always build forms with `to_form/2` (`assign(socket, form: to_form(...))`, `<.form for={@form} id="msg-form">`) and access fields via `@form[:field]`.
- Always add unique DOM IDs to key elements (forms, buttons) for tests: `<.form for={@form} id="product-form">`.
- App-wide template imports/aliases go in the `html_helpers` block of `tournament_ui_web.ex`.
- Elixir has no `else if`/`elseif`. Never use them; always use `cond` or `case`:

      <%= cond do %>
        <% condition -> %> ...
        <% condition2 -> %> ...
        <% true -> %> ...
      <% end %>

- Literal `{`/`}` in a `<pre>`/`<code>` block require `phx-no-curly-interpolation` on the parent tag; `<%= ... %>` still works inside it.
- Class attrs with multiple values must always use list syntax, and `if` inside `{...}` must always be wrapped in parens:

      <a class={[
        "px-2 text-white",
        @some_flag && "py-5",
        if(@other_condition, do: "border-red-500", else: "border-blue-100")
      ]}>Text</a>

  Without the `[` `]` this raises a compile syntax error on invalid HEEx attr syntax.
- Never use `<% Enum.each %>` or non-for comprehensions for template content; always use `<%= for item <- @collection do %>`.
- Always use `<%!-- comment --%>` for template comments.
- Always use `{...}` for interpolation in tag attributes and for values in tag bodies. Always use `<%= ... %>` for block constructs (if, cond, case, for) in tag bodies. `<%= %>` in an attribute or `{if ...}` for a block is a syntax error:

      <div id={@id}>
        {@my_assign}
        <%= if @some_block_condition do %>
          {@another_assign}
        <% end %>
      </div>

## Phoenix LiveView
- Never use `live_redirect`/`live_patch`; always use `<.link navigate={href}>`/`<.link patch={href}>` in templates and `push_navigate`/`push_patch` in LiveViews.
- Avoid LiveComponents unless there is a strong, specific need.
- Name LiveViews `AppWeb.WeatherLive` (`Live` suffix). The `:browser` scope is already aliased with `AppWeb`: `live "/weather", WeatherLive`.

### Streams
- Always use LiveView streams for collections instead of assigning lists: append `stream(socket, :messages, [new_msg])`; reset `stream(socket, :messages, [new_msg], reset: true)`; prepend `stream(socket, :messages, [new_msg], at: -1)`; delete `stream_delete(socket, :messages, msg)`.
- The template must set `phx-update="stream"` and a DOM id on the parent, and use each item's id as the child DOM id:

      <div id="messages" phx-update="stream">
        <div :for={{id, msg} <- @streams.messages} id={id}>{msg.text}</div>
      </div>

- Streams are not enumerable (no `Enum.filter/2`/`Enum.reject/2`). To filter, prune, or refresh, you must refetch and re-stream the whole collection with `reset: true`: `stream(:messages, list_messages(filter), reset: true)`.
- Streams do not support counting or empty states. Track counts in a separate assign. Empty state via Tailwind, valid only when it is the only block beside the for-comprehension:

      <div id="tasks" phx-update="stream">
        <div class="hidden only:block">No tasks yet</div>
        <div :for={{id, task} <- @streams.tasks} id={id}>{task.name}</div>
      </div>

- When an assign changes content inside streamed items, you MUST re-stream those items with the assign update: `stream_insert(:messages, message) |> assign(:editing_message_id, ...)`, so a `<%= if @editing_message_id == message.id do %>` branch inside the stream item takes effect.
- Never use `phx-update="append"` or `phx-update="prepend"`.

### JavaScript interop
- A `phx-hook` that manages its own DOM must also set `phx-update="ignore"`.
- Always give `phx-hook` elements a unique DOM id (compiler error otherwise).
- Never write raw `<script>` tags in HEEx. Always use a colocated hook for inline scripts: `<input ... phx-hook=".PhoneNumber" />` plus `<script :type={Phoenix.LiveView.ColocatedHook} name=".PhoneNumber">export default { mounted() { ... } }</script>`. Colocated hooks are bundled into `app.js` automatically.
- Colocated hook names MUST ALWAYS start with `.`.
- External hooks (`<div id="myhook" phx-hook="MyHook">`) live in `assets/js/` and are passed to the constructor: `new LiveSocket("/live", Socket, { hooks: { MyHook } })`.
- Server to client: `push_event/3`. Always return or rebind the socket (`socket = push_event(socket, "my_event", %{...})` or `{:noreply, push_event(socket, ...)}`); the hook receives it via `this.handleEvent("my_event", data => ...)`.
- Client to server with reply: `this.pushEvent("my_event", { one: 1 }, reply => ...)`, handled by `def handle_event("my_event", %{"one" => 1}, socket), do: {:reply, %{two: 2}, socket}`.

### LiveView tests
- Use `Phoenix.LiveViewTest` and `LazyHTML` (included) for assertions; drive forms with `render_submit/2` and `render_change/2`.
- Split major test cases into small, isolated files; start with content-exists tests, then add interaction tests.
- Always reference the element IDs you added in templates (`element/2`, `has_element/2`, selectors).
- Never test against raw HTML; always use `element/2`, `has_element/2`, and similar: `assert has_element?(view, "#my-form")`.
- Test the presence of key elements and outcomes, not text content or implementation details.
- `Phoenix.Component` functions like `<.form>` may render differently than expected; test the actual output structure.
- To debug selectors, print scoped HTML: `LazyHTML.from_fragment(render(view)) |> LazyHTML.filter("your-complex-selector") |> IO.inspect(label: "Matches")`.

### Forms
- From params: `assign(socket, form: to_form(params))` (string keys expected); nested: `to_form(user_params, as: :user)`.
- From changesets: `%MyApp.Users.User{} |> Ecto.Changeset.change() |> to_form()`; data, params, errors, and `:as` come from the changeset, and submitted params arrive under `%{"user" => user_params}`.
- Template: `<.form for={@form} id="todo-form" phx-change="validate" phx-submit="save"><.input field={@form[:field]} type="text" /></.form>`.
- You are FORBIDDEN from accessing the changeset in the template (`<.form for={@changeset}>`, `@changeset[:field]`).
- Never use `<.form let={f} ...>`; always use `<.form for={@form} ...>` driven by a `to_form/2` assign derived from a changeset.
