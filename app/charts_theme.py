"""Shared Plotly styling. Colors are theme-neutral (mid-slate text, translucent grid) so charts are legible on both the light
and the dark UI, including when dark mode follows the operating system rather than the in-app toggle."""
from __future__ import annotations

import plotly.graph_objects as go

TEXT = "#94a3b8"
GRID = "rgba(148,163,184,.25)"


def neutralize(fig: go.Figure) -> go.Figure:
    fig.update_layout(
        template="plotly_white", paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        font=dict(family="Inter, system-ui, sans-serif", size=12, color=TEXT), legend=dict(font=dict(color=TEXT)),
    )
    fig.update_xaxes(gridcolor=GRID, linecolor=GRID, zerolinecolor=GRID, tickfont=dict(color=TEXT), title_font=dict(color=TEXT))
    fig.update_yaxes(gridcolor=GRID, linecolor=GRID, zerolinecolor=GRID, tickfont=dict(color=TEXT), title_font=dict(color=TEXT))
    return fig


def apply_theme(fig: go.Figure, dark: bool = False) -> go.Figure:  # `dark` kept for call-site compatibility
    neutralize(fig)
    fig.update_layout(margin=dict(l=10, r=10, t=10, b=10), showlegend=isinstance(fig.data[0], go.Pie) if fig.data else False)
    return fig
