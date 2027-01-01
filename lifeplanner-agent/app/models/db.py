"""
SQLAlchemy ORM モデル。

Phase 1 は Household と Transaction の 2 テーブルのみ。
金額は Numeric(14, 0) で円単位 Integer 相当に保持する（float を避ける）。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Household(Base):
    __tablename__ = "households"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    transactions: Mapped[list[Transaction]] = relationship(
        back_populates="household",
        cascade="all, delete-orphan",
        lazy="noload",
    )


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        UniqueConstraint("household_id", "source_id", name="uq_transactions_household_source"),
        Index("ix_transactions_household_date", "household_id", "date"),
        Index("ix_transactions_household_category", "household_id", "category"),
        Index("ix_transactions_household_canonical", "household_id", "canonical_category"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    household_id: Mapped[str] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # MF の ID（同一家計内で一意）
    source_id: Mapped[str] = mapped_column(String(128), nullable=False)
    date: Mapped[date] = mapped_column(Date, nullable=False)
    content: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 0), nullable=False)
    account: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    category: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    subcategory: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # 自社 canonical カテゴリ (MF 大項目 → mf_to_canonical.yaml で変換)
    canonical_category: Mapped[str] = mapped_column(String(64), nullable=False, default="other")
    # 固定費/変動費/収入 の区分 (fixed/variable/income)
    expense_type: Mapped[str] = mapped_column(String(16), nullable=False, default="variable")
    memo: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_transfer: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_target: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # 最後にこの行を変えた取り込み (import_batches.id)。SQLite の列追加に合わせて外部キーは付けない
    import_batch_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # ME から消えた時刻。値があれば集計にも一覧にも出さない
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    household: Mapped[Household] = relationship(back_populates="transactions", lazy="noload")


class ImportBatch(Base):
    """CSV の取り込み 1 回分。原本は data/archive/<archive_name> にある。"""

    __tablename__ = "import_batches"
    __table_args__ = (
        Index("ix_import_batches_household_status", "household_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    household_id: Mapped[str] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False
    )
    # applied (反映済み) / held (確定待ち) / discarded (確定されず、同じ期間の別の取り込みが来た)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    archive_name: Mapped[str] = mapped_column(String(128), nullable=False)
    # ファイル名から読めた期間。わからなければ空
    period_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    period_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    row_count: Mapped[int] = mapped_column(Integer, nullable=False)
    inserted_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    removed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # この取り込みのあと、取り込み忘れを知らせた時刻 (1 回だけ知らせるため)
    stale_notified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class HouseholdMember(Base):
    """世帯メンバー (F2)。配偶者・子供・扶養家族を管理。"""

    __tablename__ = "household_members"
    __table_args__ = (
        Index("ix_members_household", "household_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    household_id: Mapped[str] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    # owner / spouse / child / dependent
    relation: Mapped[str] = mapped_column(String(32), nullable=False)
    birth_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # 雇用形態: employed / self_employed / student / retired / none
    employment_status: Mapped[str] = mapped_column(String(32), nullable=False, default="none")
    annual_income: Mapped[Decimal] = mapped_column(Numeric(14, 0), nullable=False, default=0)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Asset(Base):
    """資産 (F2)。現預金・投資・不動産など。"""

    __tablename__ = "assets"
    __table_args__ = (
        Index("ix_assets_household", "household_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    household_id: Mapped[str] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False
    )
    # cash / deposit / investment / real_estate / other
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    value: Mapped[Decimal] = mapped_column(Numeric(16, 0), nullable=False)
    as_of: Mapped[date] = mapped_column(Date, nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Liability(Base):
    """負債 (F2)。住宅ローン・車ローン・その他。"""

    __tablename__ = "liabilities"
    __table_args__ = (
        Index("ix_liabilities_household", "household_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    household_id: Mapped[str] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False
    )
    # mortgage / car_loan / credit_card / student_loan / other
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    balance: Mapped[Decimal] = mapped_column(Numeric(16, 0), nullable=False)
    interest_rate: Mapped[Decimal] = mapped_column(Numeric(6, 4), nullable=False, default=0)
    as_of: Mapped[date] = mapped_column(Date, nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Scenario(Base):
    """ライフプランシナリオ。ベース前提と複数イベントの集合を保持する。"""

    __tablename__ = "scenarios"
    __table_args__ = (
        Index("ix_scenarios_household", "household_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    household_id: Mapped[str] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    # HouseholdProfile + SimulationAssumptions を JSON に保持(Phase 2 用の簡易実装)
    base_assumptions: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    events: Mapped[list[LifeEvent]] = relationship(
        back_populates="scenario",
        cascade="all, delete-orphan",
        lazy="noload",
    )
    results: Mapped[list[SimulationResultRow]] = relationship(
        back_populates="scenario",
        cascade="all, delete-orphan",
        lazy="noload",
    )


class LifeEvent(Base):
    """シナリオに紐づくライフイベント。event_type と params_json で可変パラメータを保持。"""

    __tablename__ = "life_events"
    __table_args__ = (
        Index("ix_life_events_scenario", "scenario_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    scenario_id: Mapped[int] = mapped_column(
        ForeignKey("scenarios.id", ondelete="CASCADE"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)  # "E01" 等
    start_year: Mapped[int] = mapped_column(Integer, nullable=False)
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    scenario: Mapped[Scenario] = relationship(back_populates="events", lazy="noload")


class LineUserLink(Base):
    """LINE userId と世帯 (household) の紐付け。

    同じ世帯を複数の LINE ユーザー (夫婦など) で共有することを許可する。
    主キーは line_user_id なので、一人の LINE ユーザーは同時に 1 世帯のみ参加可能。
    """

    __tablename__ = "line_user_links"
    __table_args__ = (
        Index("ix_line_user_links_household", "household_id"),
    )

    line_user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    household_id: Mapped[str] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False
    )
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ProcessedEvent(Base):
    """処理済みの LINE Webhook イベント。再送された同じイベントを二度処理しないために残す。"""

    __tablename__ = "processed_events"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ConversationMessage(Base):
    """LINE での質問と答え。続きの質問に使うためだけに残し、30 日で消す (services/scheduler.py)。"""

    __tablename__ = "conversation_messages"
    __table_args__ = (
        Index("ix_conversation_messages_user_created", "line_user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    household_id: Mapped[str] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False
    )
    line_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # user / assistant
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AssetHistory(Base):
    """ME の「資産推移」の CSV にある、その日の資産の種類ごとの残高 (負債は入っていない)。"""

    __tablename__ = "asset_history"
    __table_args__ = (
        UniqueConstraint("household_id", "date", "asset_type", name="uq_asset_history_day_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    household_id: Mapped[str] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False
    )
    date: Mapped[date] = mapped_column(Date, nullable=False)
    asset_type: Mapped[str] = mapped_column(String(64), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 0), nullable=False)


class HouseholdQuestion(Base):
    """数字だけではわからず、家族に聞いたことと、その答え (services/analyst/questions.py)。"""

    __tablename__ = "household_questions"
    __table_args__ = (
        UniqueConstraint("household_id", "key", name="uq_household_questions_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    household_id: Mapped[str] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(String(160), nullable=False)  # 同じことを二度聞かないための名前
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    asset_type: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 0), nullable=False)
    deposit_source_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # 聞くもとになった分析の期間。答えをもらったら同じ期間で調べ直す
    period_from: Mapped[date] = mapped_column(Date, nullable=False)
    period_to: Mapped[date] = mapped_column(Date, nullable=False)
    asked_to: Mapped[str] = mapped_column(String(64), nullable=False)
    asked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # 答えの意味。空ならまだ答えが無い
    meaning: Mapped[str | None] = mapped_column(String(16), nullable=True)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")  # 答えたときの言葉
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Receipt(Base):
    """LINE で送られたレシート 1 枚 (services/receipts/)。写真は <DATA_DIR>/receipts/ にあり、期限で消す。"""

    __tablename__ = "receipts"
    __table_args__ = (
        UniqueConstraint("household_id", "image_sha256", name="uq_receipts_image"),
        Index("ix_receipts_household_day", "household_id", "purchased_on"),
        # 1 つの明細につながるレシートは 1 枚だけ
        Index("uq_receipts_transaction", "household_id", "transaction_source_id", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    household_id: Mapped[str] = mapped_column(
        ForeignKey("households.id", ondelete="CASCADE"), nullable=False
    )
    image_name: Mapped[str | None] = mapped_column(String(64), nullable=True)  # 期限で消したら空
    image_sha256: Mapped[str] = mapped_column(String(64), nullable=False)  # 受け取った写真のもの
    # waiting (読み取り待ち) / ok / check (要確認。内訳に使わない) / unread (読めなかった)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    store: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    read_store: Mapped[str] = mapped_column(String(120), nullable=False, default="", server_default="")  # 写真のとおり
    purchased_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    purchased_time: Mapped[str] = mapped_column(String(5), nullable=False, default="")  # HH:MM
    total: Mapped[Decimal | None] = mapped_column(Numeric(14, 0), nullable=True)
    tax: Mapped[Decimal] = mapped_column(Numeric(14, 0), nullable=False, default=0)  # 外税のときだけ
    discount: Mapped[Decimal] = mapped_column(Numeric(14, 0), nullable=False, default=0)  # 全体への値引き
    payments: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # [{method, amount}]
    # 同じ買い物に見えるレシート。撮り直しかを聞いて、答えを待つ間だけ入れる
    duplicate_of: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 人が初めて直す前の内容。直していなければ空
    original: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    fix_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # 直しを受け付け中
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # 人が正しいと言った
    # つながっている明細 (transactions.source_id)。CSV を取り込み直しても変わらない
    transaction_source_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    matched_by: Mapped[str | None] = mapped_column(String(8), nullable=True)  # auto / user
    # これまでに聞いた明細 (source_id)。位置がボタンの番号なので、足すだけで並べ替えない
    match_asked: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default="[]")
    # 人が「違う」と答えた明細 (source_id)
    match_rejected: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default="[]")
    read_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_read_on: Mapped[date] = mapped_column(Date, nullable=False)
    sent_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ReceiptItem(Base):
    """レシートの品目 1 行。"""

    __tablename__ = "receipt_items"
    __table_args__ = (
        UniqueConstraint("receipt_id", "position", name="uq_receipt_items_position"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    receipt_id: Mapped[int] = mapped_column(
        ForeignKey("receipts.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    # 写真のとおりの品名。人が足した品は空
    read_name: Mapped[str] = mapped_column(String(120), nullable=False, default="", server_default="")
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 0), nullable=False)  # 値引き前
    discount: Mapped[Decimal] = mapped_column(Numeric(14, 0), nullable=False)
    tax_rate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    subcategory: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[str] = mapped_column(String(32), nullable=False)


class SimulationResultRow(Base):
    """シミュレーション実行結果(年次)。"""

    __tablename__ = "simulation_results"
    __table_args__ = (
        Index("ix_simulation_results_scenario_year", "scenario_id", "year"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    scenario_id: Mapped[int] = mapped_column(
        ForeignKey("scenarios.id", ondelete="CASCADE"), nullable=False
    )
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    metrics: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    scenario: Mapped[Scenario] = relationship(back_populates="results", lazy="noload")
