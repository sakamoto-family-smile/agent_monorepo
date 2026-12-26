"""答えの数字と道具の結果の照合。"""

import pytest
from services.analyst.grounding import find_ungrounded

RESULT = {
    "total_yen": 38456,
    "change_yen": -12000,
    "min_yen": 50000,
    "change_percent": 42.5,
    "a_to_b_ratio": 1.43,
    "transaction_count": 12,
    "groups": [{"name": "100円ショップ", "amount_yen": 1080}, {"name": "2100", "amount_yen": 5}],
}


@pytest.mark.parametrize(
    "answer",
    [
        "先月の食費は38,456円です。",
        "¥38,456 でした",
        "38,456円",
        "約3.8万円、およそ3万8千円、38,000円くらい",
        "3万8,456円",
        "12,000円減りました (1万2千円)",
        "42.5%増えて、約43%、1.4倍です",
        "12件、12回",
        "2026年12月1日〜12月26日、2026-12-01、12/5 のデータです",
        "上位3件です",
        "100円ショップで1,080円",
        "5万円以上の買い物はありません",
        "データがまだ取り込まれていません",
    ],
)
def test_numbers_from_the_tools_pass(answer):
    assert find_ungrounded(answer, [RESULT]) == []


@pytest.mark.parametrize(
    "answer",
    [
        "38,457円",
        "38,000円",  # 丸めたと書いていない
        "約4.8万円",
        "39,456",
        "384560",
        "43.5%",
        "13件",
        "2倍",
        "三万円",
        "2100円",  # 名前が数字だけの店
        "0円",
    ],
)
def test_other_numbers_are_caught(answer):
    assert find_ungrounded(answer, [RESULT])


def test_no_tool_results_means_no_numbers():
    assert find_ungrounded("食費は1,000円です", [])
    assert find_ungrounded("こんにちは。家計の質問に答えます", []) == []


@pytest.mark.parametrize("text", ["詳しくは https://evil.example へ", "WWW.evil.example を見て", "03-1234-5678 へ"])
def test_contacts_are_refused(text):
    assert find_ungrounded(text, [])


def test_store_name_like_a_domain_is_allowed():
    assert find_ungrounded("AMAZON.CO.JP での買い物が多めです", []) == []
