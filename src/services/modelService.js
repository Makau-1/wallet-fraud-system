// Retraining the fraud model from administrators' review decisions.
//
// Every alert an administrator has decided is a labelled example: an
// alert confirmed as fraud is fraud (1) and a dismissed alert is
// legitimate (0). The examples are rebuilt from the balances recorded
// with each transaction and sent to the scoring service, which trains a
// candidate model and compares it with the current one. The candidate
// replaces the current model only when an administrator promotes it.

const db = require('../config/db');

const ML_URL = (
    process.env.ML_URL || 'http://127.0.0.1:8000'
).replace(/\/+$/, '');

// Training 200 trees takes a few seconds, far longer than scoring one
// transaction, so these calls get their own, longer timeout.
const MODEL_TIMEOUT_MS = 120000;

// The model types used when each transaction was scored (Section 5.5.11).
const MODEL_TYPE = {
    transfer: 'TRANSFER',
    withdrawal: 'CASH_OUT',
    bank_transfer: 'CASH_OUT',
};

function parseMeta(meta) {
    if (!meta) return {};
    if (typeof meta === 'object') return meta;
    try {
        return JSON.parse(meta);
    } catch (error) {
        return {};
    }
}

// The transaction exactly as the model saw it when it was scored.
function featuresOf(meta, amount) {
    const type = MODEL_TYPE[meta.type];
    if (!type || meta.sender_balance_before === undefined) return null;

    const isTransfer = meta.type === 'transfer';
    return {
        type,
        amount: Number(amount),
        oldbalanceOrg: Number(meta.sender_balance_before),
        newbalanceOrig: Number(meta.sender_balance_after),
        oldbalanceDest: isTransfer ? Number(meta.receiver_balance_before) : 0,
        newbalanceDest: isTransfer ? Number(meta.receiver_balance_after) : 0,
    };
}

async function reviewedExamples() {
    const [rows] = await db.execute(
        `SELECT t.amount, t.metadata, fa.status
         FROM fraud_alerts fa
         JOIN transactions t ON t.id = fa.transaction_id
         WHERE fa.status IN ('confirmed_fraud', 'cleared')
         ORDER BY fa.id`
    );

    const examples = [];
    const counts = { fraud: 0, legitimate: 0, skipped: 0 };

    rows.forEach(row => {
        const features = featuresOf(parseMeta(row.metadata), row.amount);
        if (!features || Object.values(features).some(v => typeof v === 'number' && !Number.isFinite(v))) {
            counts.skipped += 1;
            return;
        }
        const label = row.status === 'confirmed_fraud' ? 1 : 0;
        examples.push({ ...features, label });
        counts[label ? 'fraud' : 'legitimate'] += 1;
    });

    return { examples, counts };
}

async function ml(path, { method = 'GET', body } = {}) {
    let response;
    try {
        response = await fetch(`${ML_URL}${path}`, {
            method,
            headers: body ? { 'Content-Type': 'application/json' } : undefined,
            body: body ? JSON.stringify(body) : undefined,
            signal: AbortSignal.timeout(MODEL_TIMEOUT_MS),
        });
    } catch (error) {
        const failure = new Error('The scoring service is not available');
        failure.status = 503;
        throw failure;
    }

    let data = {};
    try {
        data = await response.json();
    } catch (error) {
        data = {};
    }

    if (!response.ok) {
        const failure = new Error(
            data.detail || `The scoring service returned ${response.status}`
        );
        failure.status = [404, 409].includes(response.status) ? response.status : 502;
        throw failure;
    }

    return data;
}

async function status() {
    const [model, reviewed] = await Promise.all([
        ml('/model'),
        reviewedExamples(),
    ]);
    return { ...model, reviewed: reviewed.counts };
}

async function retrain(actor) {
    const { examples, counts } = await reviewedExamples();
    const result = await ml('/model/retrain', {
        method: 'POST',
        body: { examples, actor },
    });
    return { ...result, reviewed: counts };
}

async function promote(actor) {
    return ml('/model/promote', { method: 'POST', body: { actor } });
}

async function rollback(actor) {
    return ml('/model/rollback', { method: 'POST', body: { actor } });
}

async function discard(actor) {
    const query = actor ? `?actor=${encodeURIComponent(actor)}` : '';
    return ml(`/model/candidate${query}`, { method: 'DELETE' });
}

module.exports = {
    status,
    retrain,
    promote,
    rollback,
    discard,
    reviewedExamples,
    featuresOf,
};
