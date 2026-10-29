using UnityEditor;
using UnityEngine;
public static class WorkflowsCompile {
    public static void Verify() {
        if (EditorApplication.isCompiling || EditorApplication.isUpdating)
            throw new System.Exception("Unity has not finished importing and compiling");
        Debug.Log("WORKFLOWS_COMPILE_OK");
    }
}
