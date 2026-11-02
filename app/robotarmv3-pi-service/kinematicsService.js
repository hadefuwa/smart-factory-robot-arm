/**
 * Kinematics Service (Server Side)
 *
 * This file moves URDF parsing + forward/inverse kinematics to the Pi server.
 * It intentionally uses simple JavaScript and a small URDF parser that supports
 * the structure used in kinematics.urdf (Electron app).
 */

function radiansToDegrees(radians) {
    return (radians * 180) / Math.PI;
}

function parseAttributes(tagText) {
    const attrs = {};
    const attrRegex = /([a-zA-Z_][a-zA-Z0-9_\-]*)\s*=\s*"([^"]*)"/g;
    let match = null;
    while ((match = attrRegex.exec(tagText)) !== null) {
        attrs[match[1]] = match[2];
    }
    return attrs;
}

function parseVector3(text, fallback) {
    if (!text || typeof text !== 'string') {
        return { x: fallback.x, y: fallback.y, z: fallback.z };
    }
    const parts = text.trim().split(/\s+/);
    return {
        x: parseFloat(parts[0]) || 0,
        y: parseFloat(parts[1]) || 0,
        z: parseFloat(parts[2]) || 0
    };
}

function parseURDF(urdfXml) {
    if (typeof urdfXml !== 'string' || !urdfXml.trim()) {
        throw new Error('URDF is empty');
    }

    const robotMatch = urdfXml.match(/<robot\b([^>]*)>/i);
    if (!robotMatch) {
        throw new Error('No robot element found in URDF');
    }
    const robotAttrs = parseAttributes(robotMatch[1] || '');
    const robotName = robotAttrs.name || 'robot';

    const links = [];
    const linkRegex = /<link\b([^>]*)\/>/gi;
    let linkMatch = null;
    while ((linkMatch = linkRegex.exec(urdfXml)) !== null) {
        const attrs = parseAttributes(linkMatch[1] || '');
        links.push({ name: attrs.name || null });
    }

    const joints = [];
    const jointRegex = /<joint\b([^>]*)>([\s\S]*?)<\/joint>/gi;
    let jointMatch = null;
    while ((jointMatch = jointRegex.exec(urdfXml)) !== null) {
        const jointAttrs = parseAttributes(jointMatch[1] || '');
        const body = jointMatch[2] || '';
        const joint = {
            name: jointAttrs.name || null,
            type: jointAttrs.type || null,
            parent: null,
            child: null,
            origin: { x: 0, y: 0, z: 0, roll: 0, pitch: 0, yaw: 0 },
            axis: { x: 0, y: 0, z: 1 },
            zeroOffsetDegrees: null,
            // Set when the joint carries an <end_tool id=".." label=".."/> tag,
            // which ties it to a tool type ID reported in register 3 of the
            // ESP32 end tool. Null for ordinary joints.
            endTool: null,
            limits: {
                lowerRadians: null,
                upperRadians: null,
                lowerDegrees: null,
                upperDegrees: null,
                effort: 0,
                velocity: 0
            }
        };

        if (jointAttrs.zero_offset_degrees !== undefined) {
            const offset = parseFloat(jointAttrs.zero_offset_degrees);
            if (!isNaN(offset)) {
                joint.zeroOffsetDegrees = offset;
            }
        }

        const parentMatch = body.match(/<parent\b([^>]*)\/>/i);
        if (parentMatch) {
            const parentAttrs = parseAttributes(parentMatch[1] || '');
            joint.parent = parentAttrs.link || null;
        }

        const childMatch = body.match(/<child\b([^>]*)\/>/i);
        if (childMatch) {
            const childAttrs = parseAttributes(childMatch[1] || '');
            joint.child = childAttrs.link || null;
        }

        const originMatch = body.match(/<origin\b([^>]*)\/>/i);
        if (originMatch) {
            const originAttrs = parseAttributes(originMatch[1] || '');
            const xyz = parseVector3(originAttrs.xyz, { x: 0, y: 0, z: 0 });
            const rpy = parseVector3(originAttrs.rpy, { x: 0, y: 0, z: 0 });
            joint.origin.x = xyz.x;
            joint.origin.y = xyz.y;
            joint.origin.z = xyz.z;
            joint.origin.roll = rpy.x;
            joint.origin.pitch = rpy.y;
            joint.origin.yaw = rpy.z;
        }

        // End tool tag: <end_tool id="3" label="Pen"/>
        const endToolMatch = body.match(/<end_tool\b([^>]*)\/>/i);
        if (endToolMatch) {
            const endToolAttrs = parseAttributes(endToolMatch[1] || '');
            const toolId = parseInt(endToolAttrs.id, 10);
            if (!isNaN(toolId)) {
                joint.endTool = {
                    id: toolId,
                    label: endToolAttrs.label || joint.name || ('Tool ' + toolId),
                    // Which powered outputs this tool has. null (attribute
                    // absent) means unknown, which the UI treats as "show
                    // everything" rather than hiding controls that may work.
                    controls: endToolAttrs.controls === undefined
                        ? null
                        : String(endToolAttrs.controls).split(',')
                              .map(c => c.trim().toLowerCase()).filter(Boolean),
                    // The length is a guess until someone measures the tool
                    provisional: endToolAttrs.provisional === 'true'
                };
            }
        }

        const axisMatch = body.match(/<axis\b([^>]*)\/>/i);
        if (axisMatch) {
            const axisAttrs = parseAttributes(axisMatch[1] || '');
            joint.axis = parseVector3(axisAttrs.xyz, { x: 0, y: 0, z: 1 });
        }

        const limitMatch = body.match(/<limit\b([^>]*)\/>/i);
        if (limitMatch) {
            const limitAttrs = parseAttributes(limitMatch[1] || '');
            if (limitAttrs.lower !== undefined) {
                const lowerRad = parseFloat(limitAttrs.lower);
                if (!isNaN(lowerRad)) {
                    joint.limits.lowerRadians = lowerRad;
                    joint.limits.lowerDegrees = radiansToDegrees(lowerRad);
                }
            }
            if (limitAttrs.upper !== undefined) {
                const upperRad = parseFloat(limitAttrs.upper);
                if (!isNaN(upperRad)) {
                    joint.limits.upperRadians = upperRad;
                    joint.limits.upperDegrees = radiansToDegrees(upperRad);
                }
            }
            if (limitAttrs.effort !== undefined) {
                const effort = parseFloat(limitAttrs.effort);
                if (!isNaN(effort)) {
                    joint.limits.effort = effort;
                }
            }
            if (limitAttrs.velocity !== undefined) {
                const velocity = parseFloat(limitAttrs.velocity);
                if (!isNaN(velocity)) {
                    joint.limits.velocity = velocity;
                }
            }
        }

        joints.push(joint);
    }

    return {
        name: robotName,
        joints: joints,
        links: links
    };
}

function multiplyMatrices(A, B) {
    const result = [
        [0, 0, 0, 0],
        [0, 0, 0, 0],
        [0, 0, 0, 0],
        [0, 0, 0, 0]
    ];
    for (let i = 0; i < 4; i++) {
        for (let j = 0; j < 4; j++) {
            for (let k = 0; k < 4; k++) {
                result[i][j] += A[i][k] * B[k][j];
            }
        }
    }
    return result;
}

function identity4x4() {
    return [
        [1, 0, 0, 0],
        [0, 1, 0, 0],
        [0, 0, 1, 0],
        [0, 0, 0, 1]
    ];
}

function positionFromMatrix(T) {
    return { x: T[0][3], y: T[1][3], z: T[2][3] };
}

function toolZAxisFromMatrix(T) {
    // Tool mounts along -Z of the J6 frame (xyz="0 0 -0.035" in URDF tool_mount).
    // At home (identity rotation) this gives {0,0,-1} = tool pointing down, matching physical reality.
    return { x: -T[0][2], y: -T[1][2], z: -T[2][2] };
}

function toolXAxisFromMatrix(T) {
    return { x: T[0][0], y: T[1][0], z: T[2][0] };
}

/**
 * Builds a consistent tool orientation frame from a desired Z-axis and a
 * rotation angle (mirrors buildToolFrame in electron-app/kinematics.js).
 * Rotation=0 gives a repeatable reference X-axis regardless of where the arm
 * is; increasing rotation spins the tool around its pointing axis.
 * @param {{ x, y, z }} desiredZ
 * @param {number} rotationDeg
 * @returns {{ xAxis: {x,y,z}, yAxis: {x,y,z}, zAxis: {x,y,z} }}
 */
function buildToolFrame(desiredZ, rotationDeg) {
    const z = normalizeVector(desiredZ);
    const ref = (Math.abs(z.z) < 0.9) ? { x: 0, y: 0, z: 1 } : { x: 1, y: 0, z: 0 };
    const dot = ref.x * z.x + ref.y * z.y + ref.z * z.z;
    const xRef = normalizeVector({ x: ref.x - dot * z.x, y: ref.y - dot * z.y, z: ref.z - dot * z.z });
    const yRef = {
        x: z.y * xRef.z - z.z * xRef.y,
        y: z.z * xRef.x - z.x * xRef.z,
        z: z.x * xRef.y - z.y * xRef.x
    };
    const c = Math.cos(rotationDeg * Math.PI / 180);
    const s = Math.sin(rotationDeg * Math.PI / 180);
    return {
        xAxis: { x: c * xRef.x - s * yRef.x, y: c * xRef.y - s * yRef.y, z: c * xRef.z - s * yRef.z },
        yAxis: { x: s * xRef.x + c * yRef.x, y: s * xRef.y + c * yRef.y, z: s * xRef.z + c * yRef.z },
        zAxis: z
    };
}

function normalizeVector(v) {
    const x = typeof v.x === 'number' ? v.x : 0;
    const y = typeof v.y === 'number' ? v.y : 0;
    const z = typeof v.z === 'number' ? v.z : 0;
    const len = Math.sqrt(x * x + y * y + z * z);
    if (len < 1e-6) return { x: 0, y: 0, z: -1 };
    return { x: x / len, y: y / len, z: z / len };
}

function originToMatrix(origin) {
    const x = origin.x || 0;
    const y = origin.y || 0;
    const z = origin.z || 0;
    const roll = origin.roll || 0;
    const pitch = origin.pitch || 0;
    const yaw = origin.yaw || 0;

    const cosR = Math.cos(roll);
    const sinR = Math.sin(roll);
    const cosP = Math.cos(pitch);
    const sinP = Math.sin(pitch);
    const cosY = Math.cos(yaw);
    const sinY = Math.sin(yaw);

    const r11 = cosY * cosP;
    const r12 = cosY * sinP * sinR - sinY * cosR;
    const r13 = cosY * sinP * cosR + sinY * sinR;
    const r21 = sinY * cosP;
    const r22 = sinY * sinP * sinR + cosY * cosR;
    const r23 = sinY * sinP * cosR - cosY * sinR;
    const r31 = -sinP;
    const r32 = cosP * sinR;
    const r33 = cosP * cosR;

    return [
        [r11, r12, r13, x],
        [r21, r22, r23, y],
        [r31, r32, r33, z],
        [0, 0, 0, 1]
    ];
}

function axisRotationMatrix(axis, angle) {
    const ax = (axis && typeof axis.x === 'number') ? axis.x : 0;
    const ay = (axis && typeof axis.y === 'number') ? axis.y : 0;
    const az = (axis && typeof axis.z === 'number') ? axis.z : 1;

    const length = Math.sqrt(ax * ax + ay * ay + az * az);
    const nx = length === 0 ? 0 : ax / length;
    const ny = length === 0 ? 0 : ay / length;
    const nz = length === 0 ? 1 : az / length;

    const cosA = Math.cos(angle);
    const sinA = Math.sin(angle);
    const oneMinusCos = 1 - cosA;

    const r11 = cosA + nx * nx * oneMinusCos;
    const r12 = nx * ny * oneMinusCos - nz * sinA;
    const r13 = nx * nz * oneMinusCos + ny * sinA;
    const r21 = ny * nx * oneMinusCos + nz * sinA;
    const r22 = cosA + ny * ny * oneMinusCos;
    const r23 = ny * nz * oneMinusCos - nx * sinA;
    const r31 = nz * nx * oneMinusCos - ny * sinA;
    const r32 = nz * ny * oneMinusCos + nx * sinA;
    const r33 = cosA + nz * nz * oneMinusCos;

    return [
        [r11, r12, r13, 0],
        [r21, r22, r23, 0],
        [r31, r32, r33, 0],
        [0, 0, 0, 1]
    ];
}

// ---------------------------------------------------------------------------
// Null-space IK helpers
// ---------------------------------------------------------------------------

function invertMat3(m) {
    const a=m[0][0], b=m[0][1], c=m[0][2];
    const d=m[1][0], e=m[1][1], f=m[1][2];
    const g=m[2][0], h=m[2][1], k=m[2][2];
    const det = a*(e*k - f*h) - b*(d*k - f*g) + c*(d*h - e*g);
    if (Math.abs(det) < 1e-9) return null;
    const inv = 1.0 / det;
    return [
        [(e*k-f*h)*inv, (c*h-b*k)*inv, (b*f-c*e)*inv],
        [(f*g-d*k)*inv, (a*k-c*g)*inv, (c*d-a*f)*inv],
        [(d*h-e*g)*inv, (b*g-a*h)*inv, (a*e-b*d)*inv]
    ];
}

function dampedPseudoinverse3xN(J, n, lambda) {
    const JJT = [[0,0,0],[0,0,0],[0,0,0]];
    for (let i = 0; i < 3; i++) {
        for (let k = 0; k < 3; k++) {
            let s = 0;
            for (let j = 0; j < n; j++) s += J[i][j] * J[k][j];
            JJT[i][k] = s;
        }
    }
    const lsq = lambda * lambda;
    JJT[0][0] += lsq; JJT[1][1] += lsq; JJT[2][2] += lsq;
    const inv = invertMat3(JJT);
    if (!inv) return null;
    const pinv = [];
    for (let j = 0; j < n; j++) {
        pinv.push([
            J[0][j]*inv[0][0] + J[1][j]*inv[1][0] + J[2][j]*inv[2][0],
            J[0][j]*inv[0][1] + J[1][j]*inv[1][1] + J[2][j]*inv[2][1],
            J[0][j]*inv[0][2] + J[1][j]*inv[1][2] + J[2][j]*inv[2][2]
        ]);
    }
    return pinv;
}

function matVec3(M, v) {
    return M.map(row => row[0]*v[0] + row[1]*v[1] + row[2]*v[2]);
}

// Gaussian elimination with partial pivoting for a small dense system (LOCAL PATCH, SF2).
function solveLinearSystem(A, b) {
    const n = b.length;
    const M = A.map((row, i) => row.slice().concat([b[i]]));
    for (let c = 0; c < n; c++) {
        let p = c;
        for (let r = c + 1; r < n; r++) if (Math.abs(M[r][c]) > Math.abs(M[p][c])) p = r;
        if (Math.abs(M[p][c]) < 1e-12) return null;
        if (p !== c) { const t = M[p]; M[p] = M[c]; M[c] = t; }
        for (let r = c + 1; r < n; r++) {
            const f = M[r][c] / M[c][c];
            for (let k = c; k <= n; k++) M[r][k] -= f * M[c][k];
        }
    }
    const x = new Array(n);
    for (let r = n - 1; r >= 0; r--) {
        let sum = M[r][n];
        for (let k = r + 1; k < n; k++) sum -= M[r][k] * x[k];
        x[r] = sum / M[r][r];
    }
    return x;
}

function nullSpaceProject(Jpos, Jpos_pinv, g, n) {
    const h = [0, 0, 0];
    for (let j = 0; j < n; j++) {
        h[0] += Jpos[0][j] * g[j];
        h[1] += Jpos[1][j] * g[j];
        h[2] += Jpos[2][j] * g[j];
    }
    const Jph = matVec3(Jpos_pinv, h);
    return g.map((gi, i) => gi - Jph[i]);
}

// ---------------------------------------------------------------------------

class RobotKinematics {
    constructor() {
        this.urdfData = null;
        this.joints = [];
        this.fixedToolJoints = [];
        this.maxReachMm = null;
        // End tools declared in the URDF, keyed by the tool type ID the ESP32
        // reports in register 3. activeEndToolId picks which one FK applies.
        this.endTools = {};
        this.activeEndToolId = 0;
        // LOCAL PATCH (SF2): joints held at a fixed angle by the solvers, {zeroBasedIndex: degrees}.
        this.lockedJoints = {};
    }

    // LOCAL PATCH (SF2): input is {"4": 0} (1-based joint number -> degrees); {} clears.
    setLockedJoints(map) {
        const out = {};
        for (const [k, v] of Object.entries(map || {})) {
            const j = parseInt(k, 10) - 1;
            if (Number.isInteger(j) && j >= 0 && j < 6 && typeof v === 'number' && isFinite(v)) out[j] = v;
        }
        this.lockedJoints = out;
        return Object.fromEntries(Object.entries(out).map(([j, v]) => [String(Number(j) + 1), v]));
    }

    loadURDF(urdfXml) {
        this.urdfData = parseURDF(urdfXml);
        this.joints = this.urdfData.joints.filter(joint => joint.type === 'revolute');
        const lastRevoluteChild = this.joints.length > 0 ? this.joints[this.joints.length - 1].child : null;
        this.fixedToolJoints = (this.urdfData.joints || []).filter(
            (j) => j.type === 'fixed' && j.parent === lastRevoluteChild
        );

        let totalLengthMm = 0;
        this.joints.forEach((joint) => {
            const ox = joint.origin.x || 0;
            const oy = joint.origin.y || 0;
            const oz = joint.origin.z || 0;
            totalLengthMm += Math.sqrt(ox * ox + oy * oy + oz * oz) * 1000;
        });
        this.fixedToolJoints.forEach((joint) => {
            const ox = joint.origin.x || 0;
            const oy = joint.origin.y || 0;
            const oz = joint.origin.z || 0;
            totalLengthMm += Math.sqrt(ox * ox + oy * oy + oz * oz) * 1000;
        });
        this.baseLengthMm = totalLengthMm;
        this.endTools = {};
        (this.urdfData.joints || []).forEach((j) => {
            if (j.endTool && Number.isFinite(j.endTool.id)) {
                this.endTools[j.endTool.id] = {
                    id: j.endTool.id,
                    label: j.endTool.label,
                    controls: j.endTool.controls,
                    provisional: !!j.endTool.provisional,
                    jointName: j.name,
                    origin: j.origin,
                    offsetMm: {
                        x: (j.origin.x || 0) * 1000,
                        y: (j.origin.y || 0) * 1000,
                        z: (j.origin.z || 0) * 1000
                    },
                    lengthMm: Math.sqrt(
                        Math.pow(j.origin.x || 0, 2) +
                        Math.pow(j.origin.y || 0, 2) +
                        Math.pow(j.origin.z || 0, 2)
                    ) * 1000
                };
            }
        });

        // Keep the selected tool if the new URDF still describes it
        if (!this.endTools[this.activeEndToolId]) {
            this.activeEndToolId = this.endTools[0] ? 0 : null;
        }
        this.updateMaxReach();
        return this.getKinematicsInfo();
    }

    /**
     * Reach is the arm plus whatever tool is fitted.
     */
    updateMaxReach() {
        const tool = this.getActiveEndTool();
        const toolMm = tool ? tool.lengthMm : 0;
        this.maxReachMm = ((this.baseLengthMm || 0) + toolMm) * 1.05;
    }

    /**
     * Selects the end tool whose kinematics apply, by the tool type ID read
     * from register 3 of the ESP32 end tool.
     * @param {number|null} toolTypeId - Tool type ID, or null for none
     * @returns {Object|null} The tool that is now active, or null
     */
    setActiveEndTool(toolTypeId) {
        const id = Number.isFinite(toolTypeId) ? toolTypeId : null;
        this.activeEndToolId = (id !== null && this.endTools[id]) ? id : (id === null ? null : id);
        this.updateMaxReach();
        return this.getActiveEndTool();
    }

    /**
     * @returns {Object|null} The active tool definition, or null if the ID is
     *   unknown to the URDF (in which case no tool offset is applied).
     */
    getActiveEndTool() {
        if (this.activeEndToolId === null || this.activeEndToolId === undefined) {
            return null;
        }
        return this.endTools[this.activeEndToolId] || null;
    }

    /**
     * @returns {Array} Every end tool the URDF describes
     */
    getEndTools() {
        return Object.keys(this.endTools)
            .map((k) => this.endTools[k])
            .sort((a, b) => a.id - b.id);
    }

    /**
     * Tool state for clients: what is fitted, whether the URDF knows it, and
     * the offset being applied.
     * @returns {Object}
     */
    getEndToolInfo() {
        const active = this.getActiveEndTool();
        return {
            activeToolTypeId: this.activeEndToolId,
            known: !!active,
            tool: active,
            tools: this.getEndTools()
        };
    }

    isConfigured() {
        return this.joints.length > 0;
    }

    getJointCount() {
        return this.joints.length;
    }

    getJointConfigs() {
        return this.joints;
    }

    getKinematicsInfo() {
        return {
            configured: this.isConfigured(),
            jointCount: this.getJointCount(),
            urdfData: this.urdfData,
            joints: this.getJointConfigs(),
            maxReachMm: this.maxReachMm,
            endTool: this.getEndToolInfo()
        };
    }

    forwardKinematics(jointAngles) {
        if (!this.isConfigured()) {
            throw new Error('URDF not loaded');
        }
        if (!Array.isArray(jointAngles) || jointAngles.length !== this.joints.length) {
            throw new Error('Invalid joint angles length');
        }

        let T = identity4x4();
        for (let i = 0; i < this.joints.length; i++) {
            const joint = this.joints[i];
            let angleDeg = jointAngles[i] || 0;
            if (typeof joint.zeroOffsetDegrees === 'number') {
                angleDeg += joint.zeroOffsetDegrees;
            }
            const angleRad = (angleDeg * Math.PI) / 180;
            const T_joint = multiplyMatrices(originToMatrix(joint.origin), axisRotationMatrix(joint.axis, angleRad));
            T = multiplyMatrices(T, T_joint);
        }

        for (let i = 0; i < this.fixedToolJoints.length; i++) {
            T = multiplyMatrices(T, originToMatrix(this.fixedToolJoints[i].origin));
        }

        // ...then the fitted end tool, so the reported point is its working tip
        const activeTool = this.getActiveEndTool();
        if (activeTool) {
            T = multiplyMatrices(T, originToMatrix(activeTool.origin));
        }

        const p = positionFromMatrix(T);
        return {
            position: { x: p.x * 1000, y: p.y * 1000, z: p.z * 1000 },
            rotation: T
        };
    }

    getForwardKinematicsSteps(jointAngles) {
        if (!this.isConfigured()) throw new Error('URDF not loaded');
        if (!Array.isArray(jointAngles) || jointAngles.length !== this.joints.length) {
            throw new Error('Invalid joint angles length');
        }

        const steps = [];
        let T = identity4x4();

        for (let i = 0; i < this.joints.length; i++) {
            const joint = this.joints[i];
            const inputAngleDeg = jointAngles[i] || 0;
            let angleDeg = inputAngleDeg;
            if (typeof joint.zeroOffsetDegrees === 'number') {
                angleDeg += joint.zeroOffsetDegrees;
            }
            const angleRad = (angleDeg * Math.PI) / 180;
            const T_joint = multiplyMatrices(originToMatrix(joint.origin), axisRotationMatrix(joint.axis, angleRad));
            T = multiplyMatrices(T, T_joint);
            steps.push({
                index: i,
                name: joint.name || `Joint ${i + 1}`,
                angleInput: inputAngleDeg,
                angleUsed: angleDeg,
                origin: joint.origin,
                axis: joint.axis,
                transform: T
            });
        }

        const activeToolForSteps = this.getActiveEndTool();
        const toolChain = this.fixedToolJoints.concat(
            activeToolForSteps
                ? [{ name: activeToolForSteps.jointName, origin: activeToolForSteps.origin }]
                : []
        );
        for (let f = 0; f < toolChain.length; f++) {
            const toolJoint = toolChain[f];
            T = multiplyMatrices(T, originToMatrix(toolJoint.origin));
            steps.push({
                index: this.joints.length + f,
                name: toolJoint.name || 'tool',
                angleInput: 0,
                angleUsed: 0,
                origin: toolJoint.origin,
                axis: { x: 0, y: 0, z: 0 },
                transform: T
            });
        }

        return { steps: steps, finalTransform: T };
    }

    /**
     * Turns the last joint so the tool's X axis matches the spin requested in
     * desiredOrientation.rotation (degrees about the tool's pointing axis).
     * Joint 6 rotates about the tool Z axis with the TCP on that axis, so the
     * spin is independent of the position / pointing-direction solve and can
     * be set after it. Both turn directions are evaluated numerically so the
     * axis sign convention never matters.
     * @param {Array<number>} angles - Solved joint angles (degrees)
     * @param {{ x, y, z, rotation?: number }} desiredOrientation
     * @returns {{ angles: Array<number>, spinErrorDeg: number|null }}
     */
    applyToolSpin(angles, desiredOrientation) {
        const numJoints = this.joints.length;
        if (!desiredOrientation || typeof desiredOrientation.rotation !== 'number' ||
            !Array.isArray(angles) || numJoints < 6 || angles.length < 6) {
            return { angles: angles, spinErrorDeg: null };
        }
        const desiredX = buildToolFrame(normalizeVector(desiredOrientation), desiredOrientation.rotation).xAxis;
        const spinError = (a) => {
            const fk = this.forwardKinematics(a);
            const tz = toolZAxisFromMatrix(fk.rotation);
            const tx = toolXAxisFromMatrix(fk.rotation);
            // Compare against the desired X projected into the tool's actual
            // plane, so a small pointing error does not masquerade as spin error.
            const d = desiredX.x * tz.x + desiredX.y * tz.y + desiredX.z * tz.z;
            const px = normalizeVector({ x: desiredX.x - d * tz.x, y: desiredX.y - d * tz.y, z: desiredX.z - d * tz.z });
            const cos = Math.max(-1, Math.min(1, tx.x * px.x + tx.y * px.y + tx.z * px.z));
            const cross = {
                x: tx.y * px.z - tx.z * px.y,
                y: tx.z * px.x - tx.x * px.z,
                z: tx.x * px.y - tx.y * px.x
            };
            const sin = cross.x * tz.x + cross.y * tz.y + cross.z * tz.z;
            return Math.atan2(sin, cos) * 180 / Math.PI; // signed, about tool Z
        };
        const j6 = this.joints[5];
        const clamp = (a) => {
            if (j6 && j6.limits) {
                if (typeof j6.limits.lowerDegrees === 'number' && a < j6.limits.lowerDegrees) a = j6.limits.lowerDegrees;
                if (typeof j6.limits.upperDegrees === 'number' && a > j6.limits.upperDegrees) a = j6.limits.upperDegrees;
            }
            return a;
        };
        const theta = spinError(angles);
        let best = angles.slice();
        let bestErr = Math.abs(theta);
        for (const sign of [1, -1]) {
            const cand = angles.slice();
            cand[5] = clamp(angles[5] + sign * theta);
            const err = Math.abs(spinError(cand));
            if (err < bestErr) { bestErr = err; best = cand; }
        }
        return { angles: best, spinErrorDeg: bestErr };
    }

    /**
     * LOCAL PATCH (SF2): position + tool-axis IK solved together.
     * The stock solver treats orientation as a weak null-space tiebreaker, so it
     * leaves the tool tilted whenever the wrist would have to move. This stacks
     * position (mm) and tool-axis error (scaled by `oriWeightMm` mm per unit
     * vector error) into one damped-least-squares step over all unlocked joints.
     * Joint limits are respected; a joint pinned at a limit has its column removed
     * so the others take up the slack. Returns best effort, never null.
     */
    _stackedOrientationIK(target, desiredToolZ, startAngles, opts) {
        const o = Object.assign({ maxIter: 300, posTolMm: 0.3, oriTol: 0.01, oriWeightMm: 60, lambda: 6 }, opts || {});
        const n = this.joints.length;
        const angles = startAngles.slice();
        for (const j of Object.keys(this.lockedJoints)) if (j < n) angles[j] = this.lockedJoints[j];
        const fd = 0.25;
        const lim = (j) => (this.joints[j] && this.joints[j].limits) || {};
        const clampJ = (a, j) => {
            const l = lim(j);
            if (typeof l.lowerDegrees === 'number' && a < l.lowerDegrees) return l.lowerDegrees;
            if (typeof l.upperDegrees === 'number' && a > l.upperDegrees) return l.upperDegrees;
            return a;
        };
        for (let j = 0; j < n; j++) angles[j] = clampJ(angles[j], j);

        const evalPose = (a) => {
            const fk = this.forwardKinematics(a);
            const tz = toolZAxisFromMatrix(fk.rotation);
            return {
                p: fk.position, tz,
                e: [target.x - fk.position.x, target.y - fk.position.y, target.z - fk.position.z,
                    o.oriWeightMm * (desiredToolZ.x - tz.x), o.oriWeightMm * (desiredToolZ.y - tz.y), o.oriWeightMm * (desiredToolZ.z - tz.z)]
            };
        };
        const summarise = (cur) => ({
            posErr: Math.hypot(cur.e[0], cur.e[1], cur.e[2]),
            oriErr: Math.hypot(cur.e[3], cur.e[4], cur.e[5]) / o.oriWeightMm
        });

        let cur = evalPose(angles);
        for (let iter = 0; iter < o.maxIter; iter++) {
            const s = summarise(cur);
            if (s.posErr < o.posTolMm && s.oriErr < o.oriTol) break;

            const J = [[], [], [], [], [], []];
            for (let j = 0; j < n; j++) {
                if (this.lockedJoints[j] !== undefined) { for (let r = 0; r < 6; r++) J[r][j] = 0; continue; }
                const orig = angles[j];
                angles[j] = orig + fd;
                const f = this.forwardKinematics(angles);
                angles[j] = orig;
                const tz = toolZAxisFromMatrix(f.rotation);
                const col = [(f.position.x - cur.p.x) / fd, (f.position.y - cur.p.y) / fd, (f.position.z - cur.p.z) / fd,
                             o.oriWeightMm * (tz.x - cur.tz.x) / fd, o.oriWeightMm * (tz.y - cur.tz.y) / fd, o.oriWeightMm * (tz.z - cur.tz.z) / fd];
                for (let r = 0; r < 6; r++) J[r][j] = col[r];
            }
            // DLS step: dq = Jt (J Jt + lambda^2 I)^-1 e. If a joint on a limit would be pushed
            // further out, drop its column and solve again so the other joints take up the slack.
            let dq = null;
            for (let pass = 0; pass < 3; pass++) {
                const A = [];
                for (let r = 0; r < 6; r++) {
                    A.push([]);
                    for (let c = 0; c < 6; c++) {
                        let sum = 0;
                        for (let j = 0; j < n; j++) sum += J[r][j] * J[c][j];
                        A[r].push(sum + (r === c ? o.lambda * o.lambda : 0));
                    }
                }
                const y = solveLinearSystem(A, cur.e);
                if (!y) { dq = null; break; }
                dq = [];
                let dropped = false;
                for (let j = 0; j < n; j++) {
                    let d = 0;
                    for (let r = 0; r < 6; r++) d += J[r][j] * y[r];
                    const l = lim(j);
                    const outLow = typeof l.lowerDegrees === 'number' && angles[j] <= l.lowerDegrees + 1e-6 && d < 0;
                    const outHigh = typeof l.upperDegrees === 'number' && angles[j] >= l.upperDegrees - 1e-6 && d > 0;
                    if (outLow || outHigh) { for (let r = 0; r < 6; r++) J[r][j] = 0; dropped = true; d = 0; }
                    dq.push(d);
                }
                if (!dropped) break;
            }
            if (!dq) break;
            let moved = 0;
            for (let j = 0; j < n; j++) {
                if (this.lockedJoints[j] !== undefined) continue;
                const d = Math.max(-4, Math.min(4, 0.7 * dq[j]));
                const next = clampJ(angles[j] + d, j);
                moved += Math.abs(next - angles[j]);
                angles[j] = next;
            }
            cur = evalPose(angles);
            if (moved < 1e-4) break;   // stuck against limits
        }
        const s = summarise(cur);
        return { angles, posErr: s.posErr, oriErrDeg: Math.asin(Math.min(1, s.oriErr / 2)) * 2 * 180 / Math.PI };
    }

    inverseKinematics(targetPose, initialAngles) {
        if (!this.isConfigured()) throw new Error('URDF not loaded');
        if (!targetPose || typeof targetPose.x !== 'number' || typeof targetPose.y !== 'number' || typeof targetPose.z !== 'number') {
            throw new Error('Invalid target pose');
        }

        const numJoints = this.joints.length;
        const hasOrientationTarget = !!(targetPose && targetPose.orientation);
        const desiredToolZ = hasOrientationTarget ? normalizeVector(targetPose.orientation) : { x: 0, y: 0, z: -1 };

        if (this.maxReachMm) {
            const distance = Math.sqrt(targetPose.x * targetPose.x + targetPose.y * targetPose.y + targetPose.z * targetPose.z);
            if (distance > this.maxReachMm + 10) return null;
        }

        const angles = [];
        for (let i = 0; i < numJoints; i++) {
            if (initialAngles && Array.isArray(initialAngles) && typeof initialAngles[i] === 'number') {
                angles.push(initialAngles[i]);
            } else {
                angles.push(0);
            }
        }
        for (const j of Object.keys(this.lockedJoints)) if (j < numJoints) angles[j] = this.lockedJoints[j];  // LOCAL PATCH (SF2)
        const seedAngles = angles.slice();

        // LOCAL PATCH (SF2): with a tool direction requested, solve position and
        // direction together. Falls through to the stock solver only if this one
        // can't get the position right.
        if (hasOrientationTarget) {
            const st = this._stackedOrientationIK(targetPose, desiredToolZ, angles);
            if (st && st.posErr <= 2.0) {
                return this.applyToolSpin(st.angles, targetPose.orientation).angles;
            }
        }

        const maxIterations = 800;
        const positionToleranceMm = 0.3;
        const finiteDifferenceDeg = 0.25;
        const lambda = 0.5;               // DLS damping factor (singularity robustness)
        const posStepSize = 0.7;          // fraction of pseudoinverse step (handles nonlinearity)
        const nullSpaceGain = 0.3;        // orientation correction gain in null space
        const maxDeltaPerIterDeg = 4.0;

        for (let iter = 0; iter < maxIterations; iter++) {
            const fkResult = this.forwardKinematics(angles);
            const currentPos = fkResult.position;
            const currentToolZ = toolZAxisFromMatrix(fkResult.rotation);

            const errX = targetPose.x - currentPos.x;
            const errY = targetPose.y - currentPos.y;
            const errZ = targetPose.z - currentPos.z;
            const positionErrorLength = Math.sqrt(errX * errX + errY * errY + errZ * errZ);

            let oriErrX = 0;
            let oriErrY = 0;
            let oriErrZ = 0;
            let orientationErrorLength = 0;
            if (hasOrientationTarget) {
                oriErrX = desiredToolZ.x - currentToolZ.x;
                oriErrY = desiredToolZ.y - currentToolZ.y;
                oriErrZ = desiredToolZ.z - currentToolZ.z;
                orientationErrorLength = Math.sqrt(oriErrX * oriErrX + oriErrY * oriErrY + oriErrZ * oriErrZ);
            }

            // Combined convergence: both position AND orientation must be within tolerance
            const posConverged = positionErrorLength < positionToleranceMm;
            const oriConverged = !hasOrientationTarget || orientationErrorLength < 0.05;
            if (posConverged && oriConverged) break;

            const Jpos = [
                new Array(numJoints).fill(0),
                new Array(numJoints).fill(0),
                new Array(numJoints).fill(0)
            ];
            const Jori = hasOrientationTarget ? [
                new Array(numJoints).fill(0),
                new Array(numJoints).fill(0),
                new Array(numJoints).fill(0)
            ] : null;

            for (let j = 0; j < numJoints; j++) {
                const originalAngle = angles[j];
                angles[j] = originalAngle + finiteDifferenceDeg;
                const fkPlus = this.forwardKinematics(angles);
                angles[j] = originalAngle;

                Jpos[0][j] = (fkPlus.position.x - currentPos.x) / finiteDifferenceDeg;
                Jpos[1][j] = (fkPlus.position.y - currentPos.y) / finiteDifferenceDeg;
                Jpos[2][j] = (fkPlus.position.z - currentPos.z) / finiteDifferenceDeg;

                if (hasOrientationTarget && Jori) {
                    const toolZPlus = toolZAxisFromMatrix(fkPlus.rotation);
                    Jori[0][j] = (toolZPlus.x - currentToolZ.x) / finiteDifferenceDeg;
                    Jori[1][j] = (toolZPlus.y - currentToolZ.y) / finiteDifferenceDeg;
                    Jori[2][j] = (toolZPlus.z - currentToolZ.z) / finiteDifferenceDeg;
                }
            }

            // LOCAL PATCH (SF2): a locked joint can't help reach the target, so remove its
            // column; the other joints then make up the position error on their own.
            for (const lj of Object.keys(this.lockedJoints)) {
                for (let r = 0; r < 3; r++) { Jpos[r][lj] = 0; if (Jori) Jori[r][lj] = 0; }
            }

            // --- Null-space IK update ---
            // Primary: position via damped pseudoinverse. Secondary: orientation in null space.
            const Jpos_pinv = dampedPseudoinverse3xN(Jpos, numJoints, lambda);
            if (!Jpos_pinv) continue;

            const dq_primary = matVec3(Jpos_pinv, [errX, errY, errZ]);

            let dq_null = null;
            if (hasOrientationTarget && Jori) {
                const g_ori = [];
                for (let j = 0; j < numJoints; j++) {
                    g_ori.push(Jori[0][j]*oriErrX + Jori[1][j]*oriErrY + Jori[2][j]*oriErrZ);
                }
                dq_null = nullSpaceProject(Jpos, Jpos_pinv, g_ori, numJoints);
            } else {
                // No orientation locked — posture control: keep joints near seed configuration
                // so cross-axis position errors don't accumulate over 800 iterations.
                const g_posture = seedAngles.map((a, j) => a - angles[j]);
                dq_null = nullSpaceProject(Jpos, Jpos_pinv, g_posture, numJoints);
            }

            for (let j = 0; j < numJoints; j++) {
                if (this.lockedJoints[j] !== undefined) { angles[j] = this.lockedJoints[j]; continue; }  // LOCAL PATCH (SF2)
                let delta = posStepSize * dq_primary[j];
                if (dq_null) delta += nullSpaceGain * dq_null[j];

                angles[j] += Math.max(-maxDeltaPerIterDeg, Math.min(maxDeltaPerIterDeg, delta));

                const joint = this.joints[j];
                if (joint && joint.limits) {
                    if (typeof joint.limits.lowerDegrees === 'number' && angles[j] < joint.limits.lowerDegrees) {
                        angles[j] = joint.limits.lowerDegrees;
                    }
                    if (typeof joint.limits.upperDegrees === 'number' && angles[j] > joint.limits.upperDegrees) {
                        angles[j] = joint.limits.upperDegrees;
                    }
                }
            }
        }

        for (let i = 0; i < numJoints; i++) {
            if (!isFinite(angles[i])) return null;
        }

        const finalFk = this.forwardKinematics(angles);
        const dx = finalFk.position.x - targetPose.x;
        const dy = finalFk.position.y - targetPose.y;
        const dz = finalFk.position.z - targetPose.z;
        const finalError = Math.sqrt(dx * dx + dy * dy + dz * dz);
        if (finalError > 8.0) return null;

        if (hasOrientationTarget) {
            return this.applyToolSpin(angles, targetPose.orientation).angles;
        }
        return angles;
    }

    /**
     * Refine solution using both position and tool-Z orientation.
     * This is a beginner-friendly grid-search refinement copied from the
     * Electron app's kinematics logic.
     *
     * @param {{ x:number, y:number, z:number }} targetPose - Desired XYZ in mm
     * @param {Array<number>} baseAngles - Base joint angles in degrees
     * @param {{ x:number, y:number, z:number }} desiredOrientation - Desired tool Z axis direction
     * @returns {{ angles: Array<number>, positionErrorMm: number, orientationErrorDeg: number, achievedPosition: {x,y,z}|null }}
     */
    refineOrientationWithAccuracy(targetPose, baseAngles, desiredOrientation, referenceAngles) {
        if (!this.isConfigured() || !baseAngles || !Array.isArray(baseAngles) || !desiredOrientation) {
            return {
                angles: baseAngles || [],
                positionErrorMm: Infinity,
                orientationErrorDeg: Infinity,
                achievedPosition: null
            };
        }

        const numJoints = this.joints.length;
        if (numJoints < 3) {
            return {
                angles: baseAngles.slice(),
                positionErrorMm: Infinity,
                orientationErrorDeg: Infinity,
                achievedPosition: null
            };
        }

        // referenceAngles = arm's current position before the move.
        // Used to penalise large joint travel and avoid unnecessary flips.
        const refAngles = (Array.isArray(referenceAngles) && referenceAngles.length === numJoints)
            ? referenceAngles : null;

        // Weight for joint-travel penalty in mm-equivalent per degree of total travel.
        // 0.1 per degree: a 180° wrist flip costs 18 mm equivalent, preventing
        // unnecessary configuration flips on small jog moves while still allowing
        // large configuration changes when genuinely needed for reach.
        const jointTravelWeight = 0.1;

        const desiredZ = normalizeVector(desiredOrientation);
        const clampToLimits = (angleDeg, joint) => {
            let a = angleDeg;
            if (joint && joint.limits) {
                if (typeof joint.limits.lowerDegrees === 'number' && a < joint.limits.lowerDegrees) a = joint.limits.lowerDegrees;
                if (typeof joint.limits.upperDegrees === 'number' && a > joint.limits.upperDegrees) a = joint.limits.upperDegrees;
            }
            return a;
        };

        let orientationWeightForScore = 1.0;
        const evaluateCandidate = (angles) => {
            try {
                const fk = this.forwardKinematics(angles);
                const pos = fk.position;
                const toolZ = toolZAxisFromMatrix(fk.rotation);

                const dx = pos.x - targetPose.x;
                const dy = pos.y - targetPose.y;
                const dz = pos.z - targetPose.z;
                const positionErrorMm = Math.sqrt(dx * dx + dy * dy + dz * dz);

                const dot = desiredZ.x * toolZ.x + desiredZ.y * toolZ.y + desiredZ.z * toolZ.z;
                const clampedDot = Math.max(-1, Math.min(1, dot));
                const orientationErrorDeg = (Math.acos(clampedDot) * 180) / Math.PI;

                // Joint travel penalty: sum of |candidate - reference| across all joints.
                // Prefers solutions near the arm's current position over equivalent
                // solutions that require large joint movements or flips.
                let travelPenalty = 0;
                if (refAngles) {
                    for (let i = 0; i < numJoints; i++) {
                        travelPenalty += Math.abs(angles[i] - refAngles[i]);
                    }
                    travelPenalty *= jointTravelWeight;
                }

                const score = positionErrorMm + orientationWeightForScore * orientationErrorDeg + travelPenalty;
                return {
                    score,
                    positionErrorMm,
                    orientationErrorDeg,
                    achievedPosition: { x: pos.x, y: pos.y, z: pos.z }
                };
            } catch (e) {
                return null;
            }
        };

        // Early exit: skip expensive refinement if base IK is already accurate
        const baseEval = evaluateCandidate(baseAngles);
        if (baseEval && baseEval.positionErrorMm < 1.5 && baseEval.orientationErrorDeg < 3.0) {
            const spun = this.applyToolSpin(baseAngles.slice(), desiredOrientation);
            return {
                angles: spun.angles,
                positionErrorMm: baseEval.positionErrorMm,
                orientationErrorDeg: baseEval.orientationErrorDeg,
                spinErrorDeg: spun.spinErrorDeg,
                achievedPosition: baseEval.achievedPosition
            };
        }

        // runOnePass: search a grid of offsets for joints 0-5 (all 6 joints).
        // wristRoll2Offs controls joint 5 (J6, the final wrist roll).
        const runOnePass = (currentBase, maxPositionErrorMm, baseYawOffs, shoulderOffs, elbowOffs, wristRollOffs, wristPitchOffs, wristRoll2Offs) => {
            const baseOffs = Array.isArray(baseYawOffs) && baseYawOffs.length > 0 ? baseYawOffs : [0];
            // Joint 6 rotates about the tool Z axis, so it cannot change the tool
            // Z direction this search scores and (with the TCP on that axis) cannot
            // move the tip. Sweeping it only multiplied the grid by 12 and let the
            // travel penalty drag a requested spin back towards the reference pose,
            // so J6 is always kept at the base IK value.
            const wr2Offs = [0];
            let bestAngles = currentBase.slice();
            let bestEval = evaluateCandidate(bestAngles);

            if (!bestEval) {
                return {
                    angles: bestAngles,
                    positionErrorMm: Infinity,
                    orientationErrorDeg: Infinity,
                    achievedPosition: null
                };
            }

            for (let b = 0; b < baseOffs.length; b++) {
                for (let s = 0; s < shoulderOffs.length; s++) {
                    for (let e = 0; e < elbowOffs.length; e++) {
                        for (let r = 0; r < wristRollOffs.length; r++) {
                            for (let p = 0; p < wristPitchOffs.length; p++) {
                                for (let r2 = 0; r2 < wr2Offs.length; r2++) {
                                    const candidateAngles = currentBase.slice();

                                    if (numJoints > 0) candidateAngles[0] = clampToLimits(currentBase[0] + baseOffs[b], this.joints[0]);
                                    if (numJoints > 1) candidateAngles[1] = clampToLimits(currentBase[1] + shoulderOffs[s], this.joints[1]);
                                    if (numJoints > 2) candidateAngles[2] = clampToLimits(currentBase[2] + elbowOffs[e], this.joints[2]);
                                    if (numJoints > 3) candidateAngles[3] = clampToLimits(currentBase[3] + wristRollOffs[r], this.joints[3]);
                                    if (numJoints > 4) candidateAngles[4] = clampToLimits(currentBase[4] + wristPitchOffs[p], this.joints[4]);
                                    if (numJoints > 5) candidateAngles[5] = clampToLimits(currentBase[5] + wr2Offs[r2], this.joints[5]);

                                    const evalResult = evaluateCandidate(candidateAngles);
                                    if (!evalResult || evalResult.positionErrorMm > maxPositionErrorMm) continue;

                                    if (evalResult.score < bestEval.score) {
                                        bestEval = evalResult;
                                        bestAngles = candidateAngles.slice();
                                    }
                                }
                            }
                        }
                    }
                }
            }

            return {
                angles: bestAngles,
                positionErrorMm: bestEval.positionErrorMm,
                orientationErrorDeg: bestEval.orientationErrorDeg,
                achievedPosition: bestEval.achievedPosition
            };
        };

        const wristRollFull = [0, -30, 30, -60, 60, -90, 90, -120, 120, -150, 150, 180];
        const wristPitchFull = [0, -15, 15, -30, 30, -45, 45, -60, 60, -75, 75, -90, 90];
        // J6 full sweep — 30° steps cover full 360°
        const wristRoll2Full = [0, -30, 30, -60, 60, -90, 90, -120, 120, -150, 150, 180];

        const wristRollFine = [];
        for (let d = -180; d <= 180; d += 15) wristRollFine.push(d);
        const wristPitchFine = [];
        for (let d = -90; d <= 90; d += 10) wristPitchFine.push(d);

        const baseYawTryBothSides = [0, -180, 180, -90, 90];

        orientationWeightForScore = 5.0;
        const pass0 = runOnePass(
            baseAngles,
            25,
            baseYawTryBothSides,
            [0, -10, 10, -20, 20, -30, 30],
            [0, -10, 10, -20, 20, -30, 30],
            wristRollFull,
            wristPitchFull,
            wristRoll2Full
        );

        const pass0b = runOnePass(pass0.angles, 25, [0], [0], [0], wristRollFine, wristPitchFine, wristRoll2Full);

        orientationWeightForScore = 1.0;

        const pass1 = runOnePass(pass0b.angles, 20, [0], [0, -10, 10, -20, 20, -30, 30], [0, -10, 10, -20, 20, -30, 30], wristRollFull, wristPitchFull, wristRoll2Full);
        const pass2 = runOnePass(pass1.angles, 12, [0], [0, -8, 8, -15, 15], [0, -8, 8, -15, 15], [0, -15, 15, -30, 30, -45, 45], [0, -15, 15, -30, 30, -45, 45], [0, -15, 15, -30, 30, -45, 45]);
        const pass3 = runOnePass(pass2.angles, 6, [0], [0, -5, 5, -10, 10], [0, -5, 5, -10, 10], [0, -10, 10, -20, 20, -30, 30], [0, -10, 10, -20, 20, -30, 30], [0, -10, 10, -20, 20]);
        const pass4 = runOnePass(pass3.angles, 3, [0], [0, -2, 2, -5, 5], [0, -2, 2, -5, 5], [0, -5, 5, -10, 10], [0, -5, 5, -10, 10], [0, -5, 5, -10, 10]);
        const pass5 = runOnePass(pass4.angles, 12, [0, -5, 5], [0, -3, 3, -6, 6, -10, 10], [0, -3, 3, -6, 6, -10, 10], [0, -3, 3, -6, 6, -10, 10], [0, -3, 3, -6, 6, -10, 10], [0, -3, 3, -6, 6]);
        // Fine polish in two cheap stages rather than one 9^5 grid: this whole
        // routine runs synchronously on the server's event loop, so its cost is
        // time during which no status reaches any client.
        const pass6 = runOnePass(pass5.angles, 15, [0, -1, 1, -2, 2], [0, -1, 1, -2, 2], [0, -1, 1, -2, 2], [0, -1, 1, -2, 2], [0, -1, 1, -2, 2], [0]);
        const pass7 = runOnePass(pass6.angles, 15, [0, -0.5, 0.5], [0, -0.5, 0.5], [0, -0.5, 0.5], [0, -0.5, 0.5], [0, -0.5, 0.5], [0]);

        // J1-J5 may have moved during refinement, so re-solve the spin last.
        const spun = this.applyToolSpin(pass7.angles, desiredOrientation);
        return {
            angles: spun.angles,
            positionErrorMm: pass7.positionErrorMm,
            orientationErrorDeg: pass7.orientationErrorDeg,
            spinErrorDeg: spun.spinErrorDeg,
            achievedPosition: pass7.achievedPosition
        };
    }

    /**
     * Compute a set of joint-angle waypoints that trace a straight Cartesian line
     * from the arm's current position (derived via FK from startAngles) to targetPose.
     *
     * Intermediate points use a fast 50-iteration Jacobian transpose solver with
     * warm-starting (each step seeds from the previous solution). The final step
     * uses the full inverseKinematics() call for accuracy.
     *
     * @param {Array<number>} startAngles  - Current joint angles (degrees)
     * @param {{ x, y, z }} targetPose     - Target XYZ in mm
     * @param {{ x, y, z }|null} desiredOrientation - Tool Z-axis direction (null = ignore)
     * @param {number} stepMm              - Distance between waypoints in mm (default 2)
     * @returns {{ steps: Array<Array<number>>, totalDistanceMm: number, stepMm: number }}
     */
    computeLinearPath(startAngles, targetPose, desiredOrientation, stepMm) {
        if (!this.isConfigured()) throw new Error('URDF not loaded');

        const numJoints = this.joints.length;
        const effectiveStep = (typeof stepMm === 'number' && stepMm > 0) ? stepMm : 2.0;

        // FK to find starting Cartesian position
        const startFk = this.forwardKinematics(startAngles);
        const { x: x0, y: y0, z: z0 } = startFk.position;

        const dx = targetPose.x - x0;
        const dy = targetPose.y - y0;
        const dz = targetPose.z - z0;
        const totalDist = Math.sqrt(dx * dx + dy * dy + dz * dz);

        // If already within one step of the target just run the final IK
        if (totalDist < effectiveStep) {
            const finalIk = this.inverseKinematics(
                desiredOrientation ? { x: targetPose.x, y: targetPose.y, z: targetPose.z, orientation: desiredOrientation } : targetPose,
                startAngles
            );
            return { steps: finalIk ? [finalIk] : [], totalDistanceMm: totalDist, stepMm: effectiveStep };
        }

        const N = Math.ceil(totalDist / effectiveStep);
        const steps = [];
        let prevAngles = startAngles.slice();

        // Fast solver constants — relaxed for throughput, warm-started each step
        const fastMaxIter    = 60;
        const fastTolerance  = 1.0;   // mm — relaxed; final step uses full solver
        const fdDeg          = 0.25;
        const baseStepSize   = 0.025;
        const oriWeight      = 8.0;
        const maxDeltaDeg    = 4.0;
        const hasOri         = !!(desiredOrientation);
        const desiredZ       = hasOri ? normalizeVector(desiredOrientation) : null;

        const clampJoint = (angle, j) => {
            const lim = this.joints[j] && this.joints[j].limits;
            if (!lim) return angle;
            if (typeof lim.lowerDegrees === 'number' && angle < lim.lowerDegrees) return lim.lowerDegrees;
            if (typeof lim.upperDegrees === 'number' && angle > lim.upperDegrees) return lim.upperDegrees;
            return angle;
        };

        for (let s = 1; s <= N; s++) {
            const t = s / N;
            const wp = { x: x0 + dx * t, y: y0 + dy * t, z: z0 + dz * t };

            // Final waypoint: use full accurate solver
            if (s === N) {
                const fullAngles = this.inverseKinematics(
                    hasOri ? { x: wp.x, y: wp.y, z: wp.z, orientation: desiredOrientation } : wp,
                    prevAngles
                );
                steps.push(fullAngles ? fullAngles.slice() : prevAngles.slice());
                break;
            }

            // LOCAL PATCH (SF2): with a tool direction, intermediate waypoints use the
            // same position+direction solver (warm-started, few iterations) so the
            // tool stays upright along the whole path instead of snapping at the end.
            if (hasOri) {
                const st = this._stackedOrientationIK(wp, desiredZ, prevAngles, { maxIter: 40, posTolMm: 1.0, oriTol: 0.03 });
                if (st && st.posErr <= 3.0) {
                    steps.push(st.angles.slice());
                    prevAngles = st.angles;
                    continue;
                }
            }

            // Intermediate: fast Jacobian transpose with warm start
            const angles = prevAngles.slice();
            for (const lj of Object.keys(this.lockedJoints)) if (lj < numJoints) angles[lj] = this.lockedJoints[lj];  // LOCAL PATCH (SF2)
            for (let iter = 0; iter < fastMaxIter; iter++) {
                const fk = this.forwardKinematics(angles);
                const pos = fk.position;
                const errX = wp.x - pos.x, errY = wp.y - pos.y, errZ = wp.z - pos.z;
                const posErr = Math.sqrt(errX * errX + errY * errY + errZ * errZ);
                if (posErr < fastTolerance) break;

                const currentToolZ = hasOri ? toolZAxisFromMatrix(fk.rotation) : null;
                const Jp = [[], [], []];
                const Jo = hasOri ? [[], [], []] : null;

                for (let j = 0; j < numJoints; j++) {
                    const orig = angles[j];
                    angles[j] = orig + fdDeg;
                    const fkp = this.forwardKinematics(angles);
                    angles[j] = orig;

                    Jp[0][j] = (fkp.position.x - pos.x) / fdDeg;
                    Jp[1][j] = (fkp.position.y - pos.y) / fdDeg;
                    Jp[2][j] = (fkp.position.z - pos.z) / fdDeg;

                    if (hasOri && Jo) {
                        const tzp = toolZAxisFromMatrix(fkp.rotation);
                        Jo[0][j] = (tzp.x - currentToolZ.x) / fdDeg;
                        Jo[1][j] = (tzp.y - currentToolZ.y) / fdDeg;
                        Jo[2][j] = (tzp.z - currentToolZ.z) / fdDeg;
                    }
                }

                let oErrX = 0, oErrY = 0, oErrZ = 0;
                if (hasOri && currentToolZ && desiredZ) {
                    oErrX = desiredZ.x - currentToolZ.x;
                    oErrY = desiredZ.y - currentToolZ.y;
                    oErrZ = desiredZ.z - currentToolZ.z;
                }

                const ss = baseStepSize / (1 + posErr / 60);
                for (let j = 0; j < numJoints; j++) {
                    if (this.lockedJoints[j] !== undefined) continue;  // LOCAL PATCH (SF2)
                    let grad = Jp[0][j] * errX + Jp[1][j] * errY + Jp[2][j] * errZ;
                    if (hasOri && Jo) grad += oriWeight * (Jo[0][j] * oErrX + Jo[1][j] * oErrY + Jo[2][j] * oErrZ);
                    const delta = ss * grad;
                    angles[j] = clampJoint(angles[j] + Math.max(-maxDeltaDeg, Math.min(maxDeltaDeg, delta)), j);
                }
            }

            steps.push(angles.slice());
            prevAngles = angles;
        }

        return { steps, totalDistanceMm: totalDist, stepMm: effectiveStep };
    }
}

const robotKinematics = new RobotKinematics();

module.exports = {
    robotKinematics: robotKinematics
};

