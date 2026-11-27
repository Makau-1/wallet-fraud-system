const db = require('../config/db');
const modelService = require('../services/modelService');

// The administrator's email address, recorded in the model history.
async function actorOf(req) {
    try {
        const [rows] = await db.execute(
            'SELECT email FROM users WHERE id = ? LIMIT 1',
            [req.session.userId]
        );
        return rows.length ? rows[0].email : null;
    } catch (error) {
        return null;
    }
}

function fail(res, error, fallback) {
    console.error('[ModelController]', fallback + ':', error.message);
    return res.status(error.status || 500).json({
        message: error.status ? error.message : fallback,
    });
}

// GET /api/admin/model
const getModel = async (req, res) => {
    try {
        return res.status(200).json(await modelService.status());
    } catch (error) {
        return fail(res, error, 'Could not read the model status');
    }
};

// POST /api/admin/model/retrain
const retrain = async (req, res) => {
    try {
        const result = await modelService.retrain(await actorOf(req));
        return res.status(201).json({
            message: 'A candidate model was trained. Compare it with the current model before promoting it.',
            ...result,
        });
    } catch (error) {
        return fail(res, error, 'Retraining failed');
    }
};

// POST /api/admin/model/promote
const promote = async (req, res) => {
    try {
        const result = await modelService.promote(await actorOf(req));
        return res.status(200).json({
            message: `Model ${result.current} now scores every transaction.`,
            ...result,
        });
    } catch (error) {
        return fail(res, error, 'Promotion failed');
    }
};

// POST /api/admin/model/rollback
const rollback = async (req, res) => {
    try {
        const result = await modelService.rollback(await actorOf(req));
        return res.status(200).json({
            message: `Model ${result.current} has been restored.`,
            ...result,
        });
    } catch (error) {
        return fail(res, error, 'Rollback failed');
    }
};

// DELETE /api/admin/model/candidate
const discard = async (req, res) => {
    try {
        const result = await modelService.discard(await actorOf(req));
        return res.status(200).json({
            message: `Candidate ${result.discarded} was discarded.`,
            ...result,
        });
    } catch (error) {
        return fail(res, error, 'Could not discard the candidate');
    }
};

module.exports = { getModel, retrain, promote, rollback, discard };
