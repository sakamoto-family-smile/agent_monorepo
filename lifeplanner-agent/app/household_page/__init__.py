"""家計のグラフのページ (PROPOSAL-0022 4.4.6)。"""

from pathlib import Path

from household_page.data import load
from private_web import Page

PAGE = Page(name="household", directory=Path(__file__).parent / "static", load=load)
