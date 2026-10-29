defmodule TournamentUi.SourceEvidence do
  @moduledoc "Read the frozen reports linked to a work order's finding."
  alias TournamentUi.Db

  def for_order(campaign, order) do
    ref = order.payload["source_ref"] || get_in(order.payload, ["work_order", "source_ref"])
    prefix = "campaign:#{campaign.name}/finding/"

    if is_binary(ref) && String.starts_with?(ref, prefix) do
      slug = String.replace_prefix(ref, prefix, "")

      finding =
        Db.rows(
          Db.query(
            "SELECT id,title,root_cause,tracking_links,created_at FROM finding WHERE campaign_id=? AND slug=?",
            [campaign.id, slug]
          ),
          ~w(id title body links created_at)a,
          links: :list
        )
        |> List.first()

      if finding do
        snapshots =
          Db.rows(
            Db.query(
              "SELECT source_id,content_json FROM campaign_source_snapshot WHERE campaign_id=? ORDER BY source_id",
              [campaign.id]
            ),
            ~w(id material)a,
            material: :map
          )

        matched =
          Enum.filter(snapshots, fn snapshot ->
            material = snapshot.material
            report = decode(material["content"])

            urls =
              Enum.filter(
                [material["locator"], material["github_url"], report["html_url"]],
                &is_binary/1
              )

            slug == "source-#{snapshot.id}" || Enum.any?(urls, &(&1 in finding.links))
          end)

        if matched == [] do
          [
            %{
              id: "finding-#{finding.id}",
              title: finding.title,
              body: finding.body,
              links: links(finding.links),
              collected_at: nil,
              created_at: finding.created_at,
              updated_at: nil,
              state: nil,
              labels: [],
              kind: "Saved finding (original source snapshot unavailable)"
            }
          ]
        else
          Enum.map(matched, fn snapshot ->
            m = snapshot.material
            report = decode(m["content"])

            %{
              id: "source-#{snapshot.id}",
              title: report["title"] || m["name"] || "Source report",
              body: report["body"] || m["content"] || "",
              links: links([m["github_url"], report["html_url"], m["locator"]] ++ finding.links),
              collected_at: m["collected_at"],
              created_at: report["created_at"],
              updated_at: report["updated_at"],
              state: report["state"],
              labels:
                Enum.flat_map(report["labels"] || [], fn
                  %{"name" => name} when is_binary(name) -> [name]
                  name when is_binary(name) -> [name]
                  _ -> []
                end),
              kind: "Saved original report"
            }
          end)
        end
      else
        []
      end
    else
      []
    end
  end

  defp decode(value) when is_binary(value) do
    case Jason.decode(value) do
      {:ok, map} when is_map(map) -> map
      _ -> %{}
    end
  end

  defp decode(_), do: %{}

  defp links(values) do
    values
    |> Enum.filter(fn
      url when is_binary(url) ->
        uri = URI.parse(url)

        uri.scheme in ["http", "https"] && is_binary(uri.host) && uri.host != "" &&
          is_nil(uri.userinfo)

      _ ->
        false
    end)
    |> Enum.uniq()
    |> Enum.map(fn url -> %{url: url, label: url} end)
  end
end
