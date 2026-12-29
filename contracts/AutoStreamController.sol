// SPDX-License-Identifier: Apache-2.0 OR MIT
pragma solidity ^0.8.36;

/// @title IAutoStreamVault
/// @notice Isolated non-custodial vault holding registration bonds and time-weighted FIL locks (TWAL).
/// @dev Separating escrow from StreamWeightActor preserves FIP-0118 §3's core invariant:
///      "Neither [SWA nor SRA] contract ever receives or holds value."
interface IAutoStreamVault {
    struct StreamMetrics {
        uint256 emaBurnAttoFil;      // EMA of verified FIL irreversibly burned to f099
        uint256 twalAttoFil;         // Time-weighted active FIL lock (>=14d unbonding)
        uint64 hhiDiversityFp;       // D_i in [0.25e18, 1.0e18] derived from 1 / sqrt(HHI)
        uint64 createdEpoch;         // Registration epoch (enforces MIN_LIFETIME_EPOCHS)
        uint32 zeroActivityWindows;  // Consecutive zero-burn windows (enables auto-decay/eviction)
        bool active;
    }

    function regBurnAttoFil() external view returns (uint256);
    function slotBondAttoFil() external view returns (uint256);
    function getStreamMetrics(uint64 streamId) external view returns (StreamMetrics memory);
    function verifyRegistrationDeposit(uint64 streamId, address proposer) external view returns (bool);
}

/// @title AutoStreamStorage
/// @notice ERC-7201 namespaced storage layout compatible with filecoin-project/solstice SWA proxy
///         (Mainnet proxy: 0x66C11A9F6dfEC3c1557958cF9f575a023EB01421 / f03835943).
/// @dev Zero L1 f02 upgrade required: upgrades behind the existing UnanimousProxied SWA proxy.
library AutoStreamStorage {
    // keccak256(abi.encode(uint256(keccak256("filecoin.solstice.swa.autostream.v1")) - 1)) & ~bytes32(uint256(0xff))
    bytes32 internal constant STORAGE_SLOT =
        0x7c8e51d2d9c6e4b73a5a4f2d1b9c8e7a6d5c4b3a2f1e0d9c8b7a6f5e4d3c2b00;

    // Canonical FIP-0118 §2.4 constants
    uint64 internal constant DENOM = 1e18;
    uint8 internal constant MAX_STREAMS = 8;
    uint8 internal constant CORE_STREAMS_RESERVED = 2; // id=1 Consensus, id=2 SRA Service
    uint8 internal constant MAX_AUTO_STREAMS = 6;      // MAX_STREAMS - CORE_STREAMS_RESERVED
    uint16 internal constant MAX_RECIPIENTS = 64;
    uint16 internal constant MAX_TOMBSTONE_ROWS = 256;
    uint64 internal constant SWA_TIMELOCK = 20_160;    // 7 days @ 30s/epoch
    uint64 internal constant GATE_STEP = 5e16;         // 5pp per QuarterlyGateCheck step
    uint8 internal constant GATE_STEPS_MAX = 8;        // 10% -> 50%

    // BB-TWL safety rail defaults
    uint64 internal constant REBALANCE_PERIOD = 40_320;   // 14 days (2 * SWA_TIMELOCK)
    uint64 internal constant MIN_LIFETIME = 80_640;       // 28 days (4 * SWA_TIMELOCK)
    uint64 internal constant DEFAULT_W_MAX = 10e16;       // 10% cap per auto stream
    uint64 internal constant DEFAULT_DELTA_W_MAX = 25e15; // 2.5pp max change per rebalance
    uint64 internal constant EVICTION_MARGIN_FP = 15e17;  // 1.50x score required to evict weakest slot
    uint64 internal constant GAMMA_BURN_SINK_FP = 15e17;  // 1.50x R_avail virtual burn sink

    struct AutoStreamConfig {
        address vault;                  // Isolated IAutoStreamVault escrow contract
        uint64 wMaxFp;                  // Per-stream weight ceiling (<= 10%)
        uint64 deltaWMaxFp;             // Per-rebalance rate limit (<= 2.5pp)
        uint64 gammaBurnSinkFp;         // K_burn multiplier (>= 1.5e18 guarantees wash ROI < 0.85)
        uint64 lastRebalanceEpoch;      // Enforces discrete bi-weekly cadence (zero slot griefing)
        uint64 nextAutoStreamId;        // Strictly monotonic non-reused stream IDs (>= 3)
        bool autoStreamsPaused;         // Single-owner emergency pause (complements f02.CancelPending)
        bool reserveNextGateStep;       // Protects +5pp headroom for SRA QuarterlyGateCheck()
        uint64[6] activeAutoIds;        // Bounded 6-slot active automatic stream registry
        uint8 activeAutoCount;
    }

    function layout() internal pure returns (AutoStreamConfig storage cfg) {
        bytes32 slot = STORAGE_SLOT;
        assembly {
            cfg.slot := slot
        }
    }
}

/// @title IAutoStreamController
/// @notice Reference interface for SWA v2 automatic stream extension (zero L1 f02 upgrade).
interface IAutoStreamController {
    error AutoStreamsPaused();
    error RebalanceTooEarly(uint64 nextAllowedEpoch);
    error GateWindowGuardActive();
    error AutoSlotLimitReached(uint8 maxSlots);
    error EvictionMarginInsufficient(uint256 challengerScore, uint256 requiredScore);
    error MinimumLifetimeNotElapsed(uint64 streamId, uint64 unlockEpoch);
    error TombstoneDrainRequired(uint16 projectedReservedRows);
    error CoreStreamProtected(uint64 streamId);

    event AutoStreamQueued(uint64 indexed streamId, address indexed writer, uint64 activationEpoch);
    event AutoStreamEvictionQueued(uint64 indexed evictedId, uint64 indexed challengerId, uint256 scoreRatioFp);
    event AutoWeightsRebalanced(uint64 indexed effectiveEpoch, uint64 headroomFp, uint64 allocatedAutoFp, uint64 burnedResidualFp);
    event AutoStreamsPauseToggled(address indexed owner, bool paused);

    /// @notice Permissionlessly queue a new explicit automatic stream at initial weight 0.
    /// @dev Verifies registration burn & refundable bond in IAutoStreamVault; calls f02.RegisterStream
    ///      with activationEpoch >= currentEpoch + SWA_TIMELOCK (7d governance objection window).
    function openAutoStream(
        address writer,
        address[] calldata initialRecipients,
        uint64[] calldata initialShares
    ) external returns (uint64 streamId);

    /// @notice Permissionlessly evict an eligible zombie or outscored stream when all 6 slots are full.
    /// @dev Enforces MIN_LIFETIME, EVICTION_MARGIN_FP (1.5x), and verifies tombstone reservation capacity
    ///      (caller must drain stale tombstones via permissionless f02.Claim first if >= 192 rows used).
    function evictAndReplaceAutoStream(
        uint64 targetStreamId,
        address newWriter,
        address[] calldata initialRecipients,
        uint64[] calldata initialShares
    ) external returns (uint64 newStreamId);

    /// @notice Permissionless bi-weekly batch rebalance of all active automatic streams.
    /// @dev Computes BB-TWL scores, applies Virtual Burn Sink K_burn and Protected w2 Gate Headroom,
    ///      builds exact clamped-linear WeightRecord ramps, and submits ONE single f02.SetWeightRecords
    ///      batch outside QuarterlyGateCheck windows.
    function crankAutoRebalance() external;

    /// @notice Any single SWA governance owner may immediately pause auto-stream writes AND cancel
    ///         any in-flight SetWeightRecords/RegisterStream/RemoveStream inside the 7d objection window.
    function setAutoStreamsPaused(bool paused) external;
}
