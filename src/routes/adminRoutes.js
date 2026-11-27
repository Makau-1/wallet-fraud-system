
const express = require('express');
const router = express.Router();

const adminMiddleware = require('../middleware/adminMiddleware');
const fraudAlertController = require('../controllers/fraudAlertController');
const modelController = require('../controllers/modelController');

router.get(
    '/fraud-alerts',
    adminMiddleware,
    fraudAlertController.getFraudAlerts
);

router.patch(
    '/fraud-alerts/:id/status',
    adminMiddleware,
    fraudAlertController.updateFraudAlertStatus
);

// Retraining the model from review decisions (FR-13)
router.get('/model', adminMiddleware, modelController.getModel);
router.post('/model/retrain', adminMiddleware, modelController.retrain);
router.post('/model/promote', adminMiddleware, modelController.promote);
router.post('/model/rollback', adminMiddleware, modelController.rollback);
router.delete('/model/candidate', adminMiddleware, modelController.discard);

module.exports = router;
