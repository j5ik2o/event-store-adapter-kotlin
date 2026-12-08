// -*- mode: Bluespec; -*-
//
// dynamodb_occ.qnt の薄い MBT（Model-Based Testing）ラッパー。
// 既存の dynamodb_occ.qnt・dynamodb_occ_test.qnt・quint-verify.json を変更せず、
// Kotlin 公開 API（getLatestSnapshotById / getEventsByIdSinceSeqNr /
// persistEvent / persistEventAndSnapshot）に対応する単一ステップ操作のみを
// quint run --mbt --out-itf で生成する。

module dynamodb_occ_mbt_base {
  const AGGREGATES: Set[int]
  const WRITERS: Set[int]
  const MAX_SEQ: int

  import dynamodb_occ(
    AGGREGATES = AGGREGATES,
    WRITERS = WRITERS,
    MAX_SEQ = MAX_SEQ,
    CHECK_HEAD_OCC = true,
    CHECK_JOURNAL_NOT_EXISTS = true,
    CHECK_SNAPSHOT_SEQ_MATCH = true,
    ATOMIC_TX = true,
    REPLAY_FROM_SNAP_PLUS_ONE = true
  ) as occ from "./dynamodb_occ"

  // qualified import (as occ) 経由では定数が直接見えない（QNT404）ため再公開する
  pure val MBT_WRITERS: Set[int] = WRITERS
  pure val MBT_AGGREGATES: Set[int] = AGGREGATES

  action init: bool = occ::init

  // getLatestSnapshotById に対応する単一ステップ原子的読取り（2 相読取り ReadHeadOnly/ReadSnapOnly を除外）
  action readLatestSnapshot(w: int, a: int): bool = all {
    MBT_WRITERS.contains(w),
    MBT_AGGREGATES.contains(a),
    occ::writers.get(w).phase == occ::Idle,
    val curHeadSeq = occ::headSeq.get(a)
    val hasHead = curHeadSeq > 0
    val curSnapSeq = occ::snapSeq.get(a)
    val hasSnap = hasHead and curSnapSeq > 0
    val obsSnapSeq = if (hasSnap) curSnapSeq else 0
    val obsSnapBits = if (hasSnap) occ::snapBits.get(a) else occ::emptyBits
    val snapAhead = hasSnap and obsSnapSeq > curHeadSeq
    val nextW = {
      ...occ::idleWriter,
      phase: occ::SnapshotReadDone,
      aid: a,
      observedHeadSeq: curHeadSeq,
      observedHasSnap: hasSnap,
      observedSnapSeq: obsSnapSeq,
      observedSnapBits: obsSnapBits,
    }
    all {
      occ::journal' = occ::journal,
      occ::headSeq' = occ::headSeq,
      occ::headLastEventId' = occ::headLastEventId,
      occ::snapSeq' = occ::snapSeq,
      occ::snapBits' = occ::snapBits,
      occ::writers' = occ::writers.put(w, nextW),
      occ::nextEventId' = occ::nextEventId,
      occ::commitLog' = occ::commitLog,
      occ::commitCount' = occ::commitCount,
      occ::flags' = { ...occ::flags, hasSnapAheadOfHead: occ::flags.hasSnapAheadOfHead or snapAhead },
    },
  }

  // Conflict 後の再読込み（retryAfterConflict + readSnapshotSecond を単一ステップに統合）
  action retryReadLatestSnapshot(w: int): bool = all {
    MBT_WRITERS.contains(w),
    occ::writers.get(w).phase == occ::Conflict,
    val curW = occ::writers.get(w)
    val a = curW.aid
    val curHeadSeq = occ::headSeq.get(a)
    val hasHead = curHeadSeq > 0
    val curSnapSeq = occ::snapSeq.get(a)
    val hasSnap = hasHead and curSnapSeq > 0
    val obsSnapSeq = if (hasSnap) curSnapSeq else 0
    val obsSnapBits = if (hasSnap) occ::snapBits.get(a) else occ::emptyBits
    val snapAhead = hasSnap and obsSnapSeq > curHeadSeq
    val nextW = {
      ...occ::idleWriter,
      phase: occ::SnapshotReadDone,
      aid: a,
      observedHeadSeq: curHeadSeq,
      observedHasSnap: hasSnap,
      observedSnapSeq: obsSnapSeq,
      observedSnapBits: obsSnapBits,
      hadConflict: true,
    }
    all {
      occ::journal' = occ::journal,
      occ::headSeq' = occ::headSeq,
      occ::headLastEventId' = occ::headLastEventId,
      occ::snapSeq' = occ::snapSeq,
      occ::snapBits' = occ::snapBits,
      occ::writers' = occ::writers.put(w, nextW),
      occ::nextEventId' = occ::nextEventId,
      occ::commitLog' = occ::commitLog,
      occ::commitCount' = occ::commitCount,
      occ::flags' = { ...occ::flags, hasSnapAheadOfHead: occ::flags.hasSnapAheadOfHead or snapAhead },
    },
  }

  action readEventsSince(w: int): bool = occ::readEventsSince(w)
  action persistEvent(w: int): bool = occ::persistEvent(w)
  action persistEventAndSnapshot(w: int): bool = occ::persistEventAndSnapshot(w)
  action finishReadOnly(w: int): bool = occ::finishReadOnly(w)
  action attemptGapWrite(w: int, a: int): bool = occ::attemptGapWrite(w, a)
  action attemptZeroSeqWrite(w: int, a: int): bool = occ::attemptZeroSeqWrite(w, a)
  action attemptMismatchedSnapshotWrite(w: int): bool = occ::attemptMismatchedSnapshotWrite(w)

  action stepMbt: bool = any {
    nondet w = MBT_WRITERS.oneOf()
    nondet a = MBT_AGGREGATES.oneOf()
    readLatestSnapshot(w, a),
    nondet w = MBT_WRITERS.oneOf()
    readEventsSince(w),
    nondet w = MBT_WRITERS.oneOf()
    persistEvent(w),
    nondet w = MBT_WRITERS.oneOf()
    persistEventAndSnapshot(w),
    nondet w = MBT_WRITERS.oneOf()
    retryReadLatestSnapshot(w),
    nondet w = MBT_WRITERS.oneOf()
    finishReadOnly(w),
    nondet w = MBT_WRITERS.oneOf()
    nondet a = MBT_AGGREGATES.oneOf()
    attemptGapWrite(w, a),
    nondet w = MBT_WRITERS.oneOf()
    nondet a = MBT_AGGREGATES.oneOf()
    attemptZeroSeqWrite(w, a),
    nondet w = MBT_WRITERS.oneOf()
    attemptMismatchedSnapshotWrite(w),
  }

  action step: bool = stepMbt

  val safety: bool = occ::safety
}

// 標準プロファイル：2 集約・3 並列ライター・MAX_SEQ=4
module dynamodbOccMbt {
  import dynamodb_occ_mbt_base(
    AGGREGATES = 1.to(2),
    WRITERS = 1.to(3),
    MAX_SEQ = 4
  ).*
}

// 高競合プロファイル：1 集約・3 並列ライター・MAX_SEQ=5
module dynamodbOccMbtHighContention {
  import dynamodb_occ_mbt_base(
    AGGREGATES = Set(1),
    WRITERS = 1.to(3),
    MAX_SEQ = 5
  ).*
}
