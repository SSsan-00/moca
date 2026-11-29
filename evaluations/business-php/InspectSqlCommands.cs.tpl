using System.Text.Json;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

// Parse the four known fixture methods only. Never load or execute the generated target.
var tree = CSharpSyntaxTree.ParseText(File.ReadAllText(args[0]), path: args[0]);
var contract = CSharpSyntaxTree.ParseText(File.ReadAllText(args[1]), path: args[1]);
var usings = CSharpSyntaxTree.ParseText("global using System;");
var references = ((string)AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES")!).Split(Path.PathSeparator)
    .Select(path => MetadataReference.CreateFromFile(path));
var compilation = CSharpCompilation.Create("FourSql", [tree, contract, usings], references,
    new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary));
var errors = compilation.GetDiagnostics().Where(d => d.Severity == DiagnosticSeverity.Error).ToArray();
if (errors.Length != 0)
    throw new InvalidOperationException(string.Join("\n", errors.Select(e => e.ToString())));
var model = compilation.GetSemanticModel(tree);
var dbNull = compilation.GetTypeByMetadataName("System.DBNull")!;

bool IsRequestNote(ExpressionSyntax note, IParameterSymbol request) =>
    note is MemberAccessExpressionSyntax access
    && model.GetSymbolInfo(access.Expression).Symbol is IParameterSymbol receiver
    && SymbolEqualityComparer.Default.Equals(receiver, request)
    && model.GetSymbolInfo(access).Symbol is IPropertySymbol { Name: "Note", Type.SpecialType: SpecialType.System_String };

bool IsDbNull(ExpressionSyntax expression) =>
    model.GetSymbolInfo(expression).Symbol is IFieldSymbol { Name: "Value" } field
    && SymbolEqualityComparer.Default.Equals(dbNull, field.ContainingType);

string BindingValue(ExpressionSyntax expression, IParameterSymbol request)
{
    if (expression is BinaryExpressionSyntax coalesce && coalesce.IsKind(SyntaxKind.CoalesceExpression)
        && coalesce.Left is CastExpressionSyntax cast && IsRequestNote(cast.Expression, request)
        && model.GetTypeInfo(cast.Type).Type?.SpecialType == SpecialType.System_Object
        && IsDbNull(coalesce.Right))
        return "fixture:nullable-request-note";
    if (expression is ConditionalExpressionSyntax conditional
        && conditional.Condition is IsPatternExpressionSyntax test
        && test.Pattern is ConstantPatternSyntax { Expression: var constant }
        && constant.IsKind(SyntaxKind.NullLiteralExpression)
        && IsRequestNote(test.Expression, request)
        && IsDbNull(conditional.WhenTrue)
        && IsRequestNote(conditional.WhenFalse, request))
        return "fixture:nullable-request-note";
    return expression.ToString();
}

var methods = tree.GetRoot().DescendantNodes().OfType<MethodDeclarationSyntax>()
    .Select(method => {
        var parameters = model.GetDeclaredSymbol(method)!.Parameters;
        var request = parameters.Single(parameter => parameter.Name == "request");
        var commands = method.Body!.Statements.OfType<ExpressionStatementSyntax>().Select(s => s.Expression).ToArray();
        return new {
            name = method.Identifier.ValueText,
            sql = commands.OfType<AssignmentExpressionSyntax>()
                .Where(a => a.Left.ToString() == "command.CommandText")
                .Select(a => (a.Right as LiteralExpressionSyntax)?.Token.ValueText).ToArray(),
            parameters = commands.OfType<InvocationExpressionSyntax>()
                .Where(call => call.Expression.ToString() == "command.AddWithValue")
                .Select(call => new {
                    name = (call.ArgumentList.Arguments[0].Expression as LiteralExpressionSyntax)?.Token.ValueText,
                    value = BindingValue(call.ArgumentList.Arguments[1].Expression, request)
                }).ToArray()
        };
    });
Console.WriteLine(JsonSerializer.Serialize(methods));
