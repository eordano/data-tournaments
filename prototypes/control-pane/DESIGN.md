---
name: Data tournaments control pane
description: Observed visual system of the standalone HTML feedback prototype.
colors:
  canvas: "#f5f5f4"
  surface: "#ffffff"
  subtle: "#fafaf9"
  ink: "#252623"
  muted: "#666862"
  line: "#dedfd9"
  accent: "#ae481a"
  accent-soft: "#fdf0e7"
  green: "#27654a"
  green-soft: "#edf6f0"
  red: "#a23530"
  red-soft: "#fcf0ef"
typography:
  body:
    fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif'
    fontSize: "14px"
    lineHeight: 1.5
  headline:
    fontSize: "25px"
    fontWeight: 650
    lineHeight: 1.25
    letterSpacing: "-0.025em"
  code:
    fontFamily: 'ui-monospace, "SFMono-Regular", Consolas, monospace'
    fontSize: "12px"
rounded:
  control: "5px"
  workspace: "8px"
spacing:
  compact: "12px"
  standard: "24px"
  page: "32px"
components:
  button-primary:
    backgroundColor: "{colors.ink}"
    textColor: "{colors.surface}"
    rounded: "{rounded.control}"
    padding: "9px 14px"
---

# Control pane design record

## Overview
This record describes this prototype only. It inherits the existing application's neutral light surfaces, system typography, and orange selection vocabulary. The interface is a working control pane: explicit stages, editable prompts, and evidence beside decisions. These observations are provisional until user feedback.

## Colors
Graphite text and neutral surfaces establish hierarchy. Orange marks the selected step, human gates, and rework links. Green and red communicate passing and failing checks through accompanying text. Selection, caret, scrollbars, and keyboard focus use the same palette.

## Typography
System sans-serif is the interface voice; monospace is reserved for prompts, references, and code evidence. Page headings are the largest text, followed by stage headings and field labels. Secondary explanatory copy is generally 12–13px. The page heading becomes 23px on narrow screens.

## Layout
Four view links sit above the workspace. The default Recorded runs view hides the synthetic domain bar and uses campaign/lane or judgment-domain/comparison selectors, an outcome summary, and paired evidence columns. Chronological reviews use ruled rows and explicit verdict labels. The other tabs retain the domain bar. Desktop workflow uses a 224px stage rail, flexible editor, and 275px routing column within a 1680px maximum container. At 1150px the routing column moves below the editor; at 760px all content stacks and stages become a horizontally scrollable strip. Comparison columns and implementation evidence/judgment also stack on mobile. Explicit navigation focuses and reveals its destination heading.

## Elevation & Depth
Surfaces use single borders and tonal separation. Only the temporary status announcement has a soft offset shadow. Work-order evidence uses a one-pixel vertical rule.

## Shapes
Controls use small rounded corners; workspaces use slightly broader corners. Numbered step markers are circular because the sequence is meaningful. Status tags are compact rectangles with text, not decorative indicators.

## Components
Primary buttons use graphite fill; secondary buttons use outlined white surfaces; reimplementation buttons use red text and border. Inputs are native labeled controls. Human/LLM selection uses radio-backed segments. Each work-order comparison includes independent discard controls and evidence. Recorded decisions disable discard until the sample pair is reset. Feedback appears beside the implementation prompt and retains the work-order identity.

## Do's and Don'ts
Do keep evidence, next destinations, and human decision ownership visible. Do pair semantic colors with readable status text and retain visible keyboard focus. Do preserve each domain's draft while navigating. Don't imply that sample sources, check results, model decisions, or PR previews are live. Don't treat lower priority as discard or passing checks as implementation-quality approval.
